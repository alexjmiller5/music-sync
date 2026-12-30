"""Modal deployment shim - ALL infrastructure lives here, as code.

Business logic stays in src/core/ (plain Python, no Modal imports). This file
maps it onto Modal: image, secrets, the every-minute cron (live lane, hourly sync,
alert pings), operator endpoints and the app-issued-token capture endpoint.
"""

import os
from typing import Annotated

import httpx
import modal
import structlog
from fastapi import Header, Request

APP_NAME = "music-sync"  # also the Modal secret name (see justfile sync-secrets)

app = modal.App(APP_NAME)

image = (
    modal.Image.debian_slim(python_version="3.13")
    .uv_sync(extra_options="--no-dev")
    .add_local_dir("src/core", remote_path="/root/core", ignore=["**/__pycache__"])
)

secrets = [modal.Secret.from_name(APP_NAME)]


SYNC_MINUTES = 55  # a scheduled sync starts once this long has passed since the last


def _sync_due(settings, now) -> bool:
    """Whether the ten-minute check has work: an unfinished sync, or the hourly one.
    The start is recorded, so a failing sync retries hourly and an interrupted one in minutes."""
    import gzip
    import json
    from datetime import datetime, timedelta

    from core import archive

    key = f"music-sync/last-sync/{settings.workspace}.json.gz"
    raw = archive.get(settings, key)
    last = json.loads(gzip.decompress(raw))["started_at"] if raw else None
    if not last or datetime.fromisoformat(last) + timedelta(minutes=SYNC_MINUTES) <= now:
        archive.put(
            settings, key, gzip.compress(json.dumps({"started_at": now.isoformat()}).encode())
        )
        return True
    pending = _pending(settings)
    return bool(pending) and not pending.get("intent")


def _send_evidence(settings) -> None:
    """History rows waiting in the outbox; whatever fails or runs over waits for the next sync."""
    import time

    from core import outbox
    from core.hub import Hub

    try:
        sent = outbox.drain(
            settings,
            Hub(settings.soma_hub_url, settings.soma_hub_token),
            deadline=time.monotonic() + EVIDENCE_BUDGET,
        )
        structlog.get_logger().info("evidence_sent", **sent)
    except Exception as exc:
        structlog.get_logger().warning(
            "evidence_deferred", error_type=type(exc).__name__, **getattr(exc, "diagnostic", {})
        )


def _run(dry_run: bool, workspace: str = "default", scheduled: bool = False) -> dict:
    from contextlib import nullcontext
    from datetime import datetime, timezone

    from core import capture_clients, lane, quota, run, workspaces
    from core.config import Settings

    settings = workspaces.settings_for(Settings(), workspace)
    if not dry_run and not workspaces.reconcile_enabled(settings):
        return {"skipped": True}
    if scheduled and not _sync_due(settings, datetime.now(timezone.utc)):
        return {"skipped": "not due"}
    try:
        retry_at = capture_clients.spotify_retry_at(
            settings, datetime.now(timezone.utc), quota.SYNC
        )
        # Hub-only recovery sends nothing to Spotify, so a cooldown never holds it.
        if retry_at and (dry_run or not run.hub_only(_pending(settings))):
            return {
                "errors": [f"Spotify rate limited; retry not before {retry_at}"],
                "retry_at": retry_at,
            }
        if not dry_run:
            _count_plays(settings)
        hold = nullcontext() if dry_run else lane.syncing(settings, datetime.now(timezone.utc))
        with hold:
            for _ in range(3):
                log = run.reconcile(settings, dry_run=dry_run, deadline=_budget())
                if log.skipped != [run.OVERTAKEN]:
                    break
            else:
                structlog.get_logger().warning("reconcile_overtaken")
    except Exception as exc:
        retry_at = capture_clients.defer_spotify(
            settings, exc, datetime.now(timezone.utc), save=not dry_run
        )
        if retry_at:
            errors = [f"Spotify rate limited; retry not before {retry_at}"]
            structlog.get_logger().warning("reconcile_deferred", retry_at=retry_at)
            if not dry_run:
                _flag_quietly(settings, [], errors)
            return {"errors": errors, "retry_at": retry_at}
        # A stage failure before a run log exists (catalog contract, mirror load,
        # Spotify pull, archive) still reaches the flag destination. Only the
        # category is reported: exception text can carry response data.
        failure = type(exc).__name__
        if isinstance(exc, httpx.HTTPStatusError):
            service = {
                "api.spotify.com": "Spotify",
                "accounts.spotify.com": "Spotify",
                httpx.URL(settings.soma_hub_url).host: "Soma",
            }.get(exc.request.url.host, "Upstream")
            failure = f"{service} HTTP {exc.response.status_code}"
        errors = [f"reconcile stopped before applying anything: {failure}"]
        structlog.get_logger().error(
            "reconcile_failed",
            error_type=type(exc).__name__,
            failure=failure,
            **getattr(exc, "diagnostic", {}),  # names and categories only (core/hub.py)
        )
        if not dry_run:
            _flag_quietly(settings, [], errors)
        return {"errors": errors}
    if not dry_run:
        _send_evidence(settings)
        log.errors += _sync_folders(settings)
    return {
        "summary": log.summary(),
        "applied": dict(log.applied),
        "planned": log.planned,
        "review_items": log.review_items,
        "flags": log.flags,
        "errors": log.errors,
    }


def _sync_folders(settings) -> list[str]:
    """Playlist folders between Soma and Spotify; a failure waits for the next sync."""
    from core import folders
    from core.hub import Hub, with_read_retries
    from core.spotify_client import connect

    if not (settings.spotify_sp_dc and settings.spotify_sp_t):  # only the web route has folders
        return []
    try:
        hub = with_read_retries(Hub(settings.soma_hub_url, settings.soma_hub_token))
        out = folders.sync(settings, connect(settings, role="sync"), hub)
        structlog.get_logger().info("folders_synced", **out)
        return []
    except Exception as exc:
        detail = {"error_type": type(exc).__name__, **getattr(exc, "diagnostic", {})}
        structlog.get_logger().error("folders_failed", **detail)
        return [f"playlist folders not synced: {type(exc).__name__}"]


def _count_plays(settings) -> None:
    """The day's play counts onto the songs, before the sync that orders by them."""
    from datetime import datetime, timezone

    from core import mirror, plays
    from core.hub import Hub, with_read_retries

    try:
        today = datetime.now(timezone.utc).date().isoformat()
        held = plays.status(settings)
        if held["counted_on"] == today or not (held["export_end"] or held["latest"]):
            return
        hub = with_read_retries(Hub(settings.soma_hub_url, settings.soma_hub_token))
        songs = mirror.load_mirror(hub, cache=mirror.load_cache(settings)).songs
        changed = plays.count(settings, hub, songs, today)
        structlog.get_logger().info("plays_counted", changed=changed)
    except Exception as exc:  # yesterday's counts still order the playlist
        structlog.get_logger().error(
            "plays_count_failed", error_type=type(exc).__name__, **getattr(exc, "diagnostic", {})
        )


WORKER_TIMEOUT = 3600
REGION = "us"  # beside Soma's database: from Asia each catalog call takes a second, not 0.15
APPLY_BUDGET = 3000  # seconds of a call after which apply stops cleanly and stays pending
EVIDENCE_BUDGET = 300  # seconds of history delivery after a sync
DRAIN_TIMEOUT = 900
DRAIN_BUDGET = 600  # seconds of a drain call after which remaining captures wait for the next one


def _budget() -> float:
    import time

    return time.monotonic() + APPLY_BUDGET


def _workspace_ids() -> list[str]:
    from core import workspaces
    from core.config import Settings

    return workspaces.ids(Settings())


@app.function(image=image, secrets=secrets, max_containers=1, timeout=WORKER_TIMEOUT, region=REGION)
@modal.concurrent(max_inputs=1)
def worker(operation: str, body: dict | None = None):
    """One queue for the entire read/archive/plan/apply cycle across all callers."""
    body = body or {}
    if operation == "quick_likes":
        return _quick_likes(body)
    if operation == "capture":
        return _capture(body)
    if operation == "capture_access":
        return _capture_access(body)
    if operation == "workspace_admin":
        return _workspace_admin(body)
    if operation in ROLLOUT:
        from fastapi.responses import JSONResponse

        try:
            return ROLLOUT[operation](body)
        except httpx.HTTPStatusError as exc:
            # HTTPStatusError cannot round-trip through Modal's exception transport.
            retry = exc.response.headers.get("Retry-After")
            return JSONResponse(
                {"ok": False, "message": "upstream unavailable"},
                status_code=503,
                headers={"Retry-After": retry} if retry else None,
            )
    if operation != "reconcile":
        raise ValueError("unknown operation")
    if "metadata_replay" in body:
        return _metadata_replay(body)
    # RECONCILE_ENABLED is the app-wide switch for cron and mutating runs;
    # non-default workspaces additionally need their own reconcile_enabled flag.
    dry_run = body.get("dry_run") is True
    if not dry_run and os.environ.get("RECONCILE_ENABLED") != "1":
        return {"skipped": True}
    if body.get("all_workspaces") is True:  # the cron: every workspace in turn
        results = {wid: _run(False, wid, scheduled=True) for wid in _workspace_ids()}
        _alert_sync(results.get("default"))
        return results
    if body.get("workspace"):
        return _run(dry_run=dry_run, workspace=body["workspace"])
    return _run(dry_run=dry_run)


def _alert_sync(result: dict | None) -> None:
    """After the owner's scheduled sync ran: its outcome, the daily looks, and the pings."""
    from datetime import datetime, timezone

    from core import alerts
    from core.config import Settings
    from core.spotify_client import connect

    if not result or result.get("skipped"):
        return
    try:
        settings = Settings()
        if errors := result.get("errors"):
            alerts.fail("sync", "; ".join(str(e)[:300] for e in errors[:3]))
        else:
            alerts.ok("sync")
        if settings.healthchecks:
            alerts.daily(settings, connect(settings, role="sync"), datetime.now(timezone.utc))
        alerts.flush(settings, keepalive=True)
    except Exception as exc:
        structlog.get_logger().warning("alerts_failed", error_type=type(exc).__name__)


def _note_failure(exc: Exception, where: str) -> None:
    """A refused or failed Soma write has its own alert; anything else is the lane's."""
    from core import alerts
    from core.hub import HubError

    if isinstance(exc, HubError):
        detail = " ".join(f"{k}={v}" for k, v in exc.diagnostic.items())
        alerts.fail("soma", f"{where}: {detail}")
    else:
        alerts.fail("live", f"{where}: {type(exc).__name__}")


# One cron slot: every minute the live lane checks recent likes and sorts what arrived;
# every ten minutes the worker sees whether a sync is due and the last plays are collected.
@app.function(image=image, schedule=modal.Cron("* * * * *"), timeout=60, scaledown_window=2)
def reconcile_cron():
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    _spawn_drain(now.isoformat())
    if now.minute % 10:
        return None
    try:
        collect_plays.spawn()
    except Exception as exc:  # the list still holds these plays in ten minutes
        structlog.get_logger().error("plays_spawn_failed", error_type=type(exc).__name__)
    return {"call_id": worker.spawn("reconcile", {"all_workspaces": True}).object_id}


@app.function(image=image, secrets=secrets, max_containers=1, timeout=120, region=REGION)
@modal.concurrent(max_inputs=1)
def collect_plays():
    """Listening history (core/plays.py), apart from both lanes: it writes no playlist, and
    its failures hold up nothing."""
    from core import alerts, plays
    from core.config import Settings
    from core.hub import Hub
    from core.spotify_client import connect

    settings = Settings()
    try:
        out = plays.poll(
            settings,
            connect(settings, role="plays", max_429_retries=0),
            Hub(settings.soma_hub_url, settings.soma_hub_token),
        )
        structlog.get_logger().info("plays_collected", **out)
        alerts.ok("plays")
        return out
    except Exception as exc:
        status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
        detail = {"error_type": type(exc).__name__, **getattr(exc, "diagnostic", {})}
        if status:
            detail["status"] = status
        structlog.get_logger().error("plays_failed", **detail)
        alerts.fail("plays", " ".join(f"{k}={v}" for k, v in detail.items()))
        return {"error": type(exc).__name__}
    finally:
        alerts.flush(settings)


def _quick_likes(body):
    from core import alerts, quick_likes, workspaces
    from core.config import Settings

    base = Settings()

    def one(workspace):
        settings = workspaces.settings_for(base, workspace)
        if body.get("dry_run") is not True and not workspaces.reconcile_enabled(settings):
            return {"skipped": "reconciliation_disabled"}
        try:
            result = quick_likes.run(
                settings,
                dry_run=body.get("dry_run") is True,
                retry_review=body.get("retry_review") is True,
                scheduled_at=body.get("scheduled_at"),
            )
            structlog.get_logger().info("quick_likes_done", **result)
            alerts.ok("soma")
            return result
        except Exception as exc:
            _note_failure(exc, "likes")
            structlog.get_logger().error(
                "quick_likes_failed",
                error_type=type(exc).__name__,
                **getattr(exc, "diagnostic", {}),
            )
            return {"error": type(exc).__name__}

    if body.get("all_workspaces") is True:
        return {wid: one(wid) for wid in workspaces.ids(base)}
    return one(body.get("workspace", "default"))


@app.function(image=image, timeout=WORKER_TIMEOUT)
@modal.fastapi_endpoint(method="POST", requires_proxy_auth=True)
def reconcile(body: dict | None = None):
    return worker.remote("reconcile", body)


@app.function(image=image, timeout=WORKER_TIMEOUT)
@modal.fastapi_endpoint(method="POST", requires_proxy_auth=True)
def capture(body: dict):
    return worker.remote("capture", body)


@app.function(image=image, secrets=secrets, timeout=60)
@modal.asgi_app(label="capture-consumer")
def capture_consumer():
    """Accept-and-queue intake: POST / stores a capture and answers 202 at once;
    GET /<capture_id> reports what the drain has done with it."""
    return _capture_api()


@app.function(image=image, secrets=secrets, max_containers=1, timeout=DRAIN_TIMEOUT, region=REGION)
@modal.concurrent(max_inputs=1)
def capture_drain(poll_at: str | None = None):
    """The live lane, outside the serialized worker: deliver accepted captures, take new
    likes (on the cron's tick, `poll_at`), prefer album versions, then sort what arrived."""
    import time
    from datetime import datetime, timezone

    from core import alerts, capture_clients
    from core.config import Settings

    deadline = time.monotonic() + DRAIN_BUDGET
    try:
        out = capture_clients.drain(
            Settings(),
            _deliver_queued,
            datetime.now(timezone.utc),
            deadline=deadline,
            tasks=CAPTURE_TASKS,
        )
        if poll_at:
            _quick_likes({"all_workspaces": True, "scheduled_at": poll_at})
        _check_versions(deadline)
        _sort_new_songs(deadline)
        if poll_at:
            alerts.ok("live")  # the cron's tick ran to its end
        return out
    finally:
        alerts.flush(Settings())


def _check_versions(deadline: float) -> None:
    from datetime import date

    from core import soma_flags, versions

    def drain(settings, spotify, hub, now, deadline):
        def ask(item):
            with httpx.Client(timeout=30) as http:
                soma_flags.deliver_reviews(settings, http, [item], date.today().isoformat())

        return versions.drain(settings, spotify, hub, now, deadline, ask)

    _each_workspace("versions", drain, deadline)


def _sort_new_songs(deadline: float) -> None:
    from core import sorting

    _each_workspace("sorting", sorting.drain, deadline)


def _each_workspace(step: str, drain, deadline: float) -> None:
    from datetime import datetime, timezone

    from core import workspaces
    from core.config import Settings
    from core.hub import Hub, with_read_retries
    from core.spotify_client import connect

    base = Settings()
    for wid in workspaces.ids(base):
        try:
            settings = workspaces.settings_for(base, wid)
            if not workspaces.reconcile_enabled(settings):
                continue
            result = drain(
                settings,
                connect(settings, max_429_retries=0),
                with_read_retries(Hub(settings.soma_hub_url, settings.soma_hub_token)),
                datetime.now(timezone.utc),
                deadline,
            )
            if any(result.values()):
                structlog.get_logger().info(f"{step}_done", **result)
        except Exception as exc:
            structlog.get_logger().error(f"{step}_failed", error_type=type(exc).__name__)
            _note_failure(exc, step)


class _CaptureTasks:
    """The drain's "Reconcile capture" task hooks, in the capture client's own workspace."""

    @staticmethod
    def _settings(client_id: str):
        from core import capture_clients, workspaces
        from core.config import Settings

        base = Settings()
        return workspaces.settings_for(base, capture_clients.client_workspace(base, client_id))

    def open(self, client_id: str, state: dict):
        from datetime import date

        from core import soma_flags

        with httpx.Client(timeout=30) as http:
            return soma_flags.open_capture_task(
                self._settings(client_id),
                http,
                {**state, "client_id": client_id},
                date.today().isoformat(),
            )

    def resolved(self, client_id: str, state: dict) -> str | None:
        """The ISRC of the version someone picked for this capture (a songs row names it).
        Only hastens the recheck and words the closing note: a failed lookup is None."""
        from core import capture as cap

        try:
            payload = state.get("payload") or {}
            row = cap.picked_song(payload, self._settings(client_id))
            return row["id"] if row else None
        except Exception as exc:
            structlog.get_logger().warning(
                "capture_pick_lookup_failed", error_type=type(exc).__name__
            )
            return None

    def close(self, client_id: str, state: dict) -> None:
        from datetime import date

        from core import soma_flags

        settings = self._settings(client_id)
        with httpx.Client(timeout=30) as http:
            soma_flags.close_capture_task(
                settings,
                http,
                state["task_id"],
                state["isrc"],
                date.today().isoformat(),
                picked=self.resolved(client_id, state),
            )

    def unavailable(self, client_id: str, state: dict) -> None:
        from datetime import date
        from core import soma_flags

        with httpx.Client(timeout=30) as http:
            soma_flags.close_capture_task(
                self._settings(client_id),
                http,
                state["task_id"],
                None,
                date.today().isoformat(),
                unavailable=True,
            )


CAPTURE_TASKS = _CaptureTasks()


def _spawn_drain(poll_at: str | None = None) -> None:
    try:
        capture_drain.spawn(poll_at)
    except Exception as exc:  # the next request, status read or cron retries it
        structlog.get_logger().error("capture_drain_spawn_failed", error_type=type(exc).__name__)


def _capture_api():
    from datetime import datetime, timezone
    from math import ceil
    from uuid import UUID

    from fastapi import BackgroundTasks, FastAPI
    from fastapi.responses import JSONResponse

    from core import capture_clients
    from core.config import Settings

    api = FastAPI()

    def client_for(authorization: str | None):
        scheme, separator, token = (authorization or "").partition(" ")
        if scheme.lower() != "bearer" or not separator or not token:
            raise capture_clients.Unauthorized
        return capture_clients.authenticate(Settings(), token)

    def unauthorized():
        return JSONResponse(
            {"ok": False, "message": "unauthorized"},
            status_code=401,
            headers={"WWW-Authenticate": "Bearer"},
        )

    def retry_after(view: dict, now: datetime) -> dict:
        if not view["retry_at"]:
            return {}
        due = datetime.fromisoformat(view["retry_at"].replace("Z", "+00:00"))
        return {"Retry-After": str(max(0, ceil((due - now).total_seconds())))}

    def due(view: dict, now: datetime) -> bool:
        return (
            view.get("reason") != "unavailable"
            and view["status"] in ("queued", "not_added")
            and not retry_after(view, now).get("Retry-After", "0").strip("0")
        )

    @api.post("/")
    def accept(
        body: dict,
        background: BackgroundTasks,
        authorization: Annotated[str | None, Header()] = None,
    ):
        try:
            client_id = client_for(authorization)
        except capture_clients.Unauthorized:
            return unauthorized()
        except Exception:
            return JSONResponse({"ok": False, "message": "capture unavailable"}, status_code=503)
        now = datetime.now(timezone.utc)
        try:
            view = capture_clients.accept(Settings(), client_id, body, now)
        except capture_clients.InvalidRequest as exc:
            return JSONResponse({"ok": False, "message": str(exc)}, status_code=422)
        except capture_clients.Conflict as exc:
            return JSONResponse({"ok": False, "message": str(exc)}, status_code=409)
        except Exception as exc:
            # Never render exception locals: settings and request credentials may be present.
            structlog.get_logger().error("capture_accept_failed", error_type=type(exc).__name__)
            return JSONResponse(
                {
                    "ok": False,
                    "message": "capture unavailable",
                    "capture_id": body.get("capture_id"),
                    "spotify_outcome": "not_added",
                },
                status_code=503,
            )
        headers = retry_after(view, now)
        if view["status"] == "added":
            # The receipt Cochlea 0.5.0 already treats as delivered.
            return JSONResponse({"ok": True, **view})
        if view["status"] == "not_added":
            message = f"Could not find {view['title']} by {view['artist']} on Spotify"
            return JSONResponse(
                {"ok": False, **view, "message": message}, status_code=422, headers=headers
            )
        if view["status"] == "rejected":
            return JSONResponse({"ok": False, **view}, status_code=403)
        if due(view, now):
            background.add_task(_spawn_drain)
        return JSONResponse({"ok": True, **view}, status_code=202, headers=headers)

    @api.get("/{capture_id}")
    def status(
        capture_id: str,
        background: BackgroundTasks,
        authorization: Annotated[str | None, Header()] = None,
    ):
        try:
            client_id = client_for(authorization)
        except capture_clients.Unauthorized:
            return unauthorized()
        except Exception:
            return JSONResponse({"ok": False, "message": "capture unavailable"}, status_code=503)
        try:
            capture_id = str(UUID(capture_id))
        except ValueError:
            return JSONResponse({"ok": False, "message": "unknown capture"}, status_code=404)
        try:
            view = capture_clients.status(Settings(), client_id, capture_id)
        except Exception:
            return JSONResponse({"ok": False, "message": "capture unavailable"}, status_code=503)
        if view is None:
            return JSONResponse({"ok": False, "message": "unknown capture"}, status_code=404)
        if due(view, datetime.now(timezone.utc)):
            background.add_task(_spawn_drain)
        return view

    return api


@app.function(image=image)
@modal.fastapi_endpoint(method="GET", label="capture-enroll")
def capture_enroll():
    """Static page an enrollment link opens; it forwards to offlineshazam://enroll."""
    from fastapi.responses import HTMLResponse

    from core.enroll_page import ENROLL_PAGE

    return HTMLResponse(ENROLL_PAGE, headers={"Cache-Control": "no-store"})


@app.function(image=image, timeout=WORKER_TIMEOUT)
@modal.fastapi_endpoint(method="POST", label="capture-access", requires_proxy_auth=True)
def capture_access(body: dict):
    return worker.remote("capture_access", body)


def _capture_access(body: dict):
    from fastapi.responses import JSONResponse

    from core import capture_clients
    from core.config import Settings

    try:
        if not isinstance(body, dict):
            raise capture_clients.InvalidRequest("body must be an object")
        if body.get("action") == "issue" and set(body) in (
            {"action", "label"},
            {"action", "label", "workspace"},
        ):
            from core import workspaces

            workspace = body.get("workspace") or "default"
            workspaces.settings_for(Settings(), workspace)  # must exist
            return capture_clients.issue(Settings(), body["label"], workspace=workspace)
        if body.get("action") == "revoke" and set(body) == {"action", "client_id"}:
            revoked = capture_clients.revoke(Settings(), body["client_id"])
            if not revoked:
                return JSONResponse(
                    {"ok": False, "message": "capture client not found"}, status_code=404
                )
            return {"ok": True, "revoked": True}
        raise capture_clients.InvalidRequest("action must be issue or revoke with exact fields")
    except capture_clients.InvalidRequest as exc:
        return JSONResponse({"ok": False, "message": str(exc)}, status_code=422)
    except KeyError as exc:  # workspaces.UnknownWorkspace
        return JSONResponse({"ok": False, "message": f"unknown workspace {exc}"}, status_code=404)
    except Exception:
        return JSONResponse({"ok": False, "message": "capture access unavailable"}, status_code=503)


def _deliver_queued(client_id: str, payload: dict, received_at: str):
    """The drain's step: the synchronous select/add/catalog delivery of one capture."""
    from datetime import datetime

    from core import capture_clients, lane, workspaces
    from core import capture as cap
    from core.config import Settings

    base = Settings()
    capture_clients.require_active(base, client_id)
    # The client's workspace decides which Spotify and Soma accounts this touches.
    settings = workspaces.settings_for(base, capture_clients.client_workspace(base, client_id))
    # A sync that is rewriting playlists goes first: wait before any Spotify call (the
    # drain keeps the capture queued and stops).
    if lane.held(settings):
        return {
            "ok": False,
            "message": "Pending recovery; retry after the original operation completes",
        }
    received = datetime.fromisoformat(received_at.replace("Z", "+00:00"))
    return capture_clients.deliver(
        settings,
        client_id,
        payload,
        lambda body: cap.resolve_track(body, None, settings),
        lambda body, selected, record: _capture(
            body, selected, settings, record, client_id=client_id, now=received, mirror_cache=False
        ),
        auto_like=lambda uri, isrc, attempted: capture_clients.save_shazam_like(
            settings, uri, isrc, attempted
        ),
    )


def _workspace_admin(body: dict):
    """Operator actions behind scripts/workspace.py (operator Modal auth only)."""
    from datetime import datetime, timezone

    from core import spotify_connect, workspaces
    from core.config import Settings

    base = Settings()
    action = body.get("action")
    if action == "list":
        return {"workspaces": workspaces.ids(base)}
    if action == "show":
        return workspaces.summary(base, body["workspace"])
    if action == "save":
        workspaces.save(base, body["workspace"], **body.get("fields", {}))
        return workspaces.summary(base, body["workspace"])
    if action == "remove":
        return {"removed": workspaces.remove(base, body["workspace"])}
    if action == "connect_link":
        return {
            "invite": spotify_connect.issue_invite(
                base, body["workspace"], datetime.now(timezone.utc)
            )
        }
    raise ValueError(f"unknown workspace action {action!r}")


@app.function(image=image, secrets=secrets, timeout=60)
@modal.fastapi_endpoint(method="GET", label="spotify-connect")
def spotify_connect_endpoint(
    request: Request,
    invite: str | None = None,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
):
    """Connect Spotify (core/spotify_connect.py): `?invite=` sends the person to
    Spotify's consent screen; Spotify returns here with `code` + `state`. This
    URL, with a trailing slash, is the redirect URI registered on the app."""
    from datetime import datetime, timezone

    from fastapi.responses import HTMLResponse, RedirectResponse

    from core import spotify_connect
    from core.config import Settings

    def page(title: str, text: str, status: int = 200):
        return HTMLResponse(spotify_connect.page(title, text), status_code=status)

    settings = Settings()
    now = datetime.now(timezone.utc)
    redirect_uri = f"https://{request.url.hostname}/"
    try:
        if error:
            return page(
                "Not connected", "Spotify access was not granted. You can close this page.", 400
            )
        if code and state:
            spotify_connect.complete(settings, state, code, redirect_uri, now, httpx.Client())
            return page(
                "Spotify connected",
                "Music Sync can now manage your playlists. You can close this page.",
            )
        if invite:
            return RedirectResponse(
                spotify_connect.authorize_url(settings, invite, redirect_uri, now)
            )
        return page("Connect Spotify", "This link is incomplete. Ask for a new one.", 400)
    except spotify_connect.InvalidInvite as exc:
        return page("Link not valid", str(exc), 400)
    except httpx.HTTPError:
        return page("Spotify did not answer", "Try the link again in a minute.", 502)


def _settings(body: dict):
    from core import workspaces
    from core.config import Settings

    return workspaces.settings_for(Settings(), body.get("workspace") or "default")


def _observe(body: dict):
    """Observation import (no Spotify writes); allowed while RECONCILE_ENABLED=0.

    `replan: true` discards a pending observation-only import so it is planned again
    from current state; it never discards a mutation, replay or package checkpoint.
    """
    import gzip
    import json

    from core import archive, run

    settings = _settings(body)
    if body.get("replan") is True:
        pending = _pending(settings)
        if pending and (pending.get("intent") or pending.get("writes") is not False):
            return {
                "applied": {},
                "flags": [],
                "errors": ["pending recovery is not an observation-only import"],
            }
        if pending:
            archive.put(
                settings, archive.pending_key(settings), gzip.compress(json.dumps(None).encode())
            )
    log = run.reconcile(settings, dry_run=False, writes=False, deadline=_budget())
    return {"applied": dict(log.applied), "flags": log.flags, "errors": log.errors}


def _preview(body: dict):
    """Gzipped full dry-run receipt; with `package`, the first run after that package."""
    import gzip
    import json
    from dataclasses import asdict

    from core import run

    log = run.reconcile(
        _settings(body),
        dry_run=True,
        package=body.get("package"),
        observation_key=body.get("observation_key"),
    )
    return gzip.compress(json.dumps(asdict(log), ensure_ascii=False, allow_nan=False).encode())


def _pending(settings):
    import gzip
    import json

    from core import archive

    saved = archive.get(settings, archive.pending_key(settings))
    return json.loads(gzip.decompress(saved)) if saved else None


def _package(body: dict):
    """Apply one confirmed rollout package; a crash resumes from the retained checkpoint."""
    import gzip
    import json
    from datetime import datetime, timezone

    from core import archive, metadata
    from core import package as pkg
    from core.hub import Hub, with_read_retries
    from core.spotify_client import SpotifyClient

    settings = _settings(body)
    doc = body.get("package")
    if not isinstance(doc, dict) or body.get("confirm") != pkg.digest(doc):
        return {"applied": False, "problems": ["confirm must equal the package digest"]}
    pending = _pending(settings)
    if pending and (pending.get("intent") != "package" or pending.get("digest") != body["confirm"]):
        return {"applied": False, "problems": ["another pending recovery must finish first"]}
    state = pending["state"] if pending else {}
    key = archive.pending_key(settings)

    def save():
        retained = {"intent": "package", "digest": body["confirm"], "state": state}
        archive.put(settings, key, gzip.compress(json.dumps(retained).encode()))

    hub = with_read_retries(Hub(settings.soma_hub_url, settings.soma_hub_token))
    metadata.require_observed_contract(hub)
    receipt = pkg.apply(
        doc, SpotifyClient(settings), hub, settings, datetime.now(timezone.utc), state, save
    )
    if not receipt.get("rate_limited"):  # a rate-limited stop resumes from this checkpoint
        archive.put(settings, key, gzip.compress(json.dumps(None).encode()))
    return receipt


def _rules(body: dict):
    import base64
    from datetime import date

    from fastapi.responses import JSONResponse

    from core import covers, mirror, smart
    from core.hub import Hub, with_read_retries
    from core.spotify_client import connect

    settings = _settings(body)
    hub = with_read_retries(Hub(settings.soma_hub_url, settings.soma_hub_token))
    m = mirror.load_playlists(hub)
    if body.get("action") == "list":
        return smart.listing(m)
    if _pending(settings):
        return JSONResponse({"ok": False, "message": "pending recovery"}, status_code=409)
    spotify = connect(settings)
    me = spotify.me()["id"]
    listing = spotify.get_playlists()
    owned = {p["id"]: p["name"] for p in listing if (p.get("owner") or {}).get("id") == me}
    try:
        if body.get("action") == "cover":  # the cover in soma; reconcile uploads it
            if body.get("playlist_id") not in owned:
                raise covers.CoverError("unknown or unowned playlist id")
            image = base64.b64decode(body["image_b64"], validate=True)
            return covers.set_cover(hub, m, body["playlist_id"], image)
        if body.get("action") == "import_covers":

            def fetch(url):  # Spotify's image CDN, not the Web API
                return httpx.get(url, timeout=30).raise_for_status().content

            return covers.seed(hub, m, listing, me, fetch, apply=body.get("apply") is True)
        return smart.configure(
            body,
            hub=hub,
            mirror=m,
            live_names=owned,
            today=date.today().isoformat(),
            spotify=spotify,
        )
    except (smart.ConfigError, covers.CoverError) as exc:
        return JSONResponse({"ok": False, "message": str(exc)}, status_code=422)


def _plays(body: dict):
    """`status`, or `export`: the counted Spotify export (scripts/plays.py)."""
    from core import plays

    settings = _settings(body)
    if body.get("action") == "export":
        return plays.load_export(settings, body["tally"])
    return plays.status(settings)


def _versions(body: dict):
    """`report`: the library lookup so far; `pick`: the owner's answers (scripts/versions.py)."""
    from core import versions
    from core.hub import Hub, with_read_retries

    settings = _settings(body)
    if body.get("action") == "pick":
        hub = with_read_retries(Hub(settings.soma_hub_url, settings.soma_hub_token))
        return versions.decide(settings, hub, body["answers"])
    return versions.report(settings)


@app.function(image=image, secrets=secrets, max_containers=1, timeout=WORKER_TIMEOUT, region=REGION)
@modal.concurrent(max_inputs=1)
def version_scan(restart: bool = False, recheck: bool = False, workspace: str = "default"):
    """Looks up the liked songs that are not on an album, beside both lanes: it reads
    Spotify through the web route only and writes nothing there. Run again to continue."""
    from datetime import datetime, timezone

    from core import quota, versions
    from core.hub import Hub, with_read_retries
    from core.spotify_client import connect

    settings = _settings({"workspace": workspace})
    return versions.scan(
        settings,
        connect(settings, role="sync", max_429_retries=0),
        with_read_retries(Hub(settings.soma_hub_url, settings.soma_hub_token)),
        datetime.now(timezone.utc),
        _budget(),
        restart=restart,
        recheck=recheck,
        may_read=lambda: quota.web_open(settings, datetime.now(timezone.utc)),
    )


def _recognitions(body: dict):
    """Create-only import of past recognitions plus the songs Shazam projection."""
    from datetime import datetime, timezone

    from core import metadata, recognition
    from core.hub import Hub, with_read_retries

    settings = _settings(body)
    if _pending(settings):
        return {"ok": False, "message": "pending recovery"}
    hub = with_read_retries(Hub(settings.soma_hub_url, settings.soma_hub_token))
    legacy = hub.pull(
        "provenance",
        ["id", "from_ref", "to_ref", "created_at", "deleted_at"],
        where={"from_kind": "shazam", "to_kind": "songs", "rel": "imported_from"},
    )
    events = list(body.get("historical") or []) + recognition.legacy_capture_events(legacy)
    songs = {r["id"] for r in hub.pull("songs", ["id", "deleted_at"]) if not r.get("deleted_at")}
    missing = sorted({(e["isrc"] or "").strip().upper() for e in events} - songs)
    if body.get("dry_run", True):
        return {
            "dry_run": True,
            "events": len(events),
            "legacy": len(events) - len(body.get("historical") or []),
            "missing_songs": missing,
        }
    columns = metadata.require_observed_contract(hub)
    receipt = recognition.import_history(settings, hub, events, datetime.now(timezone.utc))
    if not set(recognition.PROJECTION) <= columns:
        receipt.pop("known")
        return {**receipt, "projected": 0, "projection": "catalog columns missing"}
    rows = hub.pull(
        "provenance",
        recognition.PROV_COLS,
        where={"to_kind": "songs", "rel": "evidence_of", "asserted_by": "music-sync"},
    )
    projected = [
        r for r in recognition.projections(settings, rows, receipt.pop("known")) if r["id"] in songs
    ]
    hub.push("songs", projected)
    return {**receipt, "projected": len(projected), "missing_songs": missing}


ROLLOUT = {
    "observe": _observe,
    "preview": _preview,
    "package": _package,
    "rules": _rules,
    "recognitions": _recognitions,
    "plays": _plays,
    "versions": _versions,
}


def _metadata_replay(body: dict):
    from fastapi.responses import JSONResponse

    from core import metadata_replay
    from core.config import Settings
    from core.hub import HubError

    try:
        request = body["metadata_replay"]
        if (
            not isinstance(request, dict)
            or set(request) != {"archive_key", "observed_at"}
            or set(body) - {"metadata_replay", "dry_run"}
        ):
            raise ValueError("metadata_replay requires exactly archive_key and observed_at")
        dry_run = body.get("dry_run", True)
        metadata_replay.validate_request(**request, dry_run=dry_run)
        return metadata_replay.run(Settings(), **request, dry_run=dry_run)
    except (ValueError, FileNotFoundError, RuntimeError) as exc:
        status = (
            422
            if isinstance(exc, ValueError)
            else 404
            if isinstance(exc, FileNotFoundError)
            else 503
            if isinstance(exc, HubError)
            else 409
        )
        return JSONResponse({"errors": [{"code": status, "message": str(exc)}]}, status_code=status)


def _flag_quietly(settings, flags: list[str], errors: list[str]) -> None:
    """Soma flag delivery can fail on its own; never let that turn the
    documented capture response into an opaque 500."""
    from datetime import date

    import httpx
    from core import flags as flags_mod

    try:
        flags_mod.file(settings, httpx.Client(), flags, errors, date.today().isoformat(), False)
    except Exception as e:
        print(f"capture: could not file flag: {e}")


def _capture(
    body: dict,
    resolved_track: dict | None = None,
    settings=None,
    record_outcome=None,
    client_id: str | None = None,
    now=None,
    mirror_cache: bool = True,
):
    from datetime import datetime, timezone

    from fastapi.responses import JSONResponse

    from core import capture as cap
    from core.config import Settings
    from core.spotify_client import SpotifyAuthError

    s = settings or Settings()
    try:
        out = cap.capture(
            body or {},
            None,
            None,
            s,
            now or datetime.now(timezone.utc),
            resolved_track=resolved_track,
            record_outcome=record_outcome,
            client_id=client_id,
            use_cache=mirror_cache,
        )
    except SpotifyAuthError as e:
        _flag_quietly(
            s,
            [],
            [
                f"Spotify refresh token {e}: reconnect with `just workspace connect-link {s.workspace}`"
            ],
        )
        if record_outcome is not None:
            raise
        return JSONResponse(
            {"ok": False, "message": "Spotify token expired; flagged"}, status_code=503
        )
    if not out["ok"] and out["message"].startswith("Could not find"):
        _flag_quietly(
            s, [f"Add {body.get('title')} by {body.get('artist')} to new songs manually"], []
        )
    return out
