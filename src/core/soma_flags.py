"""Retained alert batches using the app's existing serialized recovery store.

Identical flags/errors on the same day form one notification batch. Human edits
are merged only after a definitive conflict; unknown patch outcomes require
readback evidence and are never blindly appended again.
"""

import copy
import gzip
import hashlib
import json
import re
from uuid import NAMESPACE_URL, uuid5

from core import archive
from core.hub import Hub, HubError, RevisionConflict


ACTIVE_START = "<!-- music-sync-active:start -->"
ACTIVE_END = "<!-- music-sync-active:end -->"
ACTIVE_BLOCK = re.compile(
    rf"^{re.escape(ACTIVE_START)}\n.*?^{re.escape(ACTIVE_END)}(?:\n|$)", re.M | re.S
)


def _active_text(issues, marker):
    lines = [
        f"- {issue} ({entry['first']} to {entry['last']})"
        + (f" Evidence: {entry['observation']}" if entry.get("observation") else "")
        for issue, entry in sorted(issues.items())
    ]
    return "\n".join(
        [
            ACTIVE_START,
            "## Active Music Sync issues",
            *(lines or ["No active issues."]),
            marker,
            ACTIVE_END,
        ]
    )


def _replace_active(notes, text):
    matches = list(ACTIVE_BLOCK.finditer(notes))
    if (
        len(matches) > 1
        or notes.count(ACTIVE_START) != len(matches)
        or notes.count(ACTIVE_END) != len(matches)
    ):
        raise HubError("ambiguous active flag section; preserve the task notes")
    if matches:
        block = matches[0]
        return notes[: block.start()] + text + "\n" + notes[block.end() :]
    return f"{text}\n\n{notes}" if notes else text


def _rows(hub, binding, where):
    columns = sorted({"id", "deleted_at", "updated_at", "hub_at", *binding["columns"].values()})
    rows = hub.scan(binding["table"], columns, where=where)
    if len({row["id"] for row in rows}) != len(rows):
        raise HubError("task scan changed during pagination")
    return rows


def _read(hub, binding, row_id):
    rows = _rows(hub, binding, {"id": row_id})
    if len(rows) > 1 or (rows and rows[0]["id"] != row_id):
        raise HubError("ambiguous task identity")
    return rows[0] if rows else None


def _new_row(record):
    binding = record["binding"]
    values = {
        **binding["defaults"],
        "title": binding["title"],
        "due": record["today"],
        "notes": record["text"],
    }
    return {
        "id": record["new_id"],
        **{binding["columns"][key]: value for key, value in values.items()},
    }


def _deliver(record, hub, save):
    binding = record["binding"]
    col = binding["columns"]
    if record["delivered"]:
        return record["target"]
    for _ in range(5):
        row = _read(hub, binding, record["target"])
        if record["mode"] == "insert":
            if row is None:
                hub.insert(binding["table"], record["row"])
            record["delivered"] = True
            save()
            return record["target"]
        if row is None:
            raise HubError("retained task target is missing")
        notes = row.get(col["notes"]) or ""
        if record["marker"] in notes:
            record["delivered"] = True
            save()
            return record["target"]
        revision = {key: row[key] for key in ("updated_at", "hub_at")}
        attempt = record.get("attempt")
        if attempt and record.get("compact") and attempt["revision"] != revision:
            # A compact batch replaces the one active section, so merging it again into
            # a newer row (or a new task) can never duplicate an earlier append.
            attempt = record["attempt"] = None
        if attempt and attempt["revision"] != revision:
            raise HubError("ambiguous prior append: newer row has no retained batch marker")
        if row.get("deleted_at") or row.get(col["status"]) not in binding["open_statuses"]:
            if attempt:
                raise HubError("ambiguous append target is no longer open")
            record.update(mode="insert", target=record["new_id"], row=_new_row(record))
            save()
            continue
        if attempt is None:
            text = record["text"]
            new_notes = (
                _replace_active(notes, text) if record.get("compact") else notes + "\n" + text
            )
            record["attempt"] = {"revision": revision, "notes": new_notes}
            save()  # Retain the exact attempt before crossing the network.
        try:
            hub.patch(
                binding["table"],
                record["target"],
                {col["notes"]: record["attempt"]["notes"]},
                record["attempt"]["revision"],
            )
        except RevisionConflict:
            record["attempt"] = None  # Definitively not applied; re-read and merge.
            save()
            continue
        record["delivered"] = True
        if record.get("compact"):
            record["attempt"] = None
        save()
        return record["target"]
    raise HubError("task kept changing; retained batch will retry")


def file_life(settings, http, flags, errors, today, complete=None, observation=None):
    endpoint = settings.soma_hub_url.rstrip("/")
    key = (
        "music-sync/flag-tasks/"
        + hashlib.sha256(settings.workspace.encode()).hexdigest()
        + ".json.gz"
    )
    raw = archive.get(settings, key)
    state = json.loads(gzip.decompress(raw)) if raw else {"endpoint": endpoint, "batches": {}}
    if state["endpoint"] != endpoint:
        if any(not record["delivered"] for record in state["batches"].values()):
            raise ValueError("retained flag tasks belong to another hub")
        # The hub URL changed (a rename) with nothing left to deliver there: start over.
        state = {"endpoint": endpoint, "batches": {}}

    def save():
        archive.put(
            settings,
            key,
            gzip.compress(json.dumps(state, ensure_ascii=False, allow_nan=False).encode()),
        )

    hub = Hub(endpoint, settings.soma_hub_token, http)
    result = None
    for record in state["batches"].values():
        if not record["delivered"]:
            result = _deliver(record, hub, save)
    compact = complete is not None
    if not flags and not errors and not (complete and state.get("active")):
        return result
    batch = [settings.workspace, today, flags, errors]
    if compact:
        batch += [complete, observation, None if complete else state.get("coverage")]
    identity = json.dumps(batch, ensure_ascii=False, separators=(",", ":"))
    digest = hashlib.sha256(identity.encode()).hexdigest()
    if digest not in state["batches"]:
        if settings.flags_task_config is None:
            raise ValueError("Soma flag task binding is required for new flag batches")
        binding = copy.deepcopy(settings.flags_task_config)
        col = binding["columns"]
        rows = _rows(hub, binding, {col["title"]: binding["title"]})
        candidates = [
            row
            for row in rows
            if not row.get("deleted_at") and row.get(col["status"]) in binding["open_statuses"]
        ]
        if "project_ids" in col and "project_ids" in binding["defaults"]:
            expected = binding["defaults"]["project_ids"]

            def same_project(row):
                value = row.get(col["project_ids"])
                return (json.loads(value) if isinstance(value, str) else value) == expected

            candidates = [row for row in candidates if same_project(row)]
        if len(candidates) > 1:
            raise HubError("multiple open flag tasks require an explicit resolution")
        marker = f"<!-- music-sync-batch:{digest} -->"
        text = (
            today
            + "\n"
            + "\n".join(
                [f"- {value}" for value in flags] + [f"- error: {value}" for value in errors]
            )
            + "\n"
            + marker
        )
        if compact:
            prior = state.get("active", {})
            issues = {} if complete else dict(prior)
            for value in [*flags, *(f"error: {error}" for error in errors)]:
                issue = " ".join(value.splitlines())
                issues[issue] = {
                    "first": prior.get(issue, {}).get("first", today),
                    "last": today,
                    "observation": observation or prior.get(issue, {}).get("observation"),
                }
            state["active"] = issues
            if complete:
                state["coverage"] = digest
            text = _active_text(issues, marker)
        row_id = uuid5(NAMESPACE_URL, "music-sync-flags-v1:" + digest).hex
        record = {
            "binding": binding,
            "marker": marker,
            "text": text,
            "today": today,
            "new_id": row_id,
            "target": candidates[0]["id"] if candidates else row_id,
            "mode": "append" if candidates else "insert",
            "attempt": None,
            "delivered": False,
        }
        if compact:
            record.update(compact=True, issues=flags, errors=errors, observation=observation)
        if not candidates:
            if compact and not state["active"]:
                record.update(delivered=True, target=None)
            else:
                record["row"] = _new_row(record)
        state["batches"][digest] = record
        save()
    return _deliver(state["batches"][digest], hub, save)


def deliver_reviews(settings, http, items, today):
    """One create-only task row per review exception; an existing row stays untouched.

    The row identity comes from the exception itself, so repeated runs, retries and
    a row the owner already closed or deleted never produce a second task.
    """
    binding = settings.flags_task_config
    if not binding or not items:
        return []
    hub = Hub(settings.soma_hub_url.rstrip("/"), settings.soma_hub_token, http)
    col = binding["columns"]
    ids = []
    for item in items:
        identity = json.dumps(
            [settings.workspace, item["id"], item.get("before_ref")], separators=(",", ":")
        )
        row_id = uuid5(NAMESPACE_URL, "music-sync-review-v1:" + identity).hex
        values = {
            **binding["defaults"],
            "title": item.get("task_title")
            or f"Music Sync review: {item.get('title') or item['isrc']} was unliked "
            "while still curated",
            "due": today,
            "notes": item.get("notes")
            or "\n".join(
                [
                    f"Recording {item['isrc']} was liked and curated, then unliked while it "
                    "stayed curated. Curated membership is kept and it is not re-liked.",
                    "Playlists: " + ", ".join(item.get("playlists") or []),
                    f"Prior like origin: {item.get('prior_like_origin')}",
                    f"Before: {item.get('before_ref')}",
                    f"After: {item.get('after_ref')}",
                    "Re-like it in Spotify to keep it, or remove it from the curated "
                    "playlists to let it go.",
                ]
            ),
        }
        hub.insert(binding["table"], {"id": row_id, **{col[k]: v for k, v in values.items()}})
        ids.append(row_id)
    return ids


def _capture_binding(settings):
    return settings.capture_task_config or settings.flags_task_config


def open_capture_task(settings, http, capture, today):
    """One create-only "Reconcile capture" task for a capture with no exact Spotify match.

    The ID comes from the workspace, client and capture, so daily rechecks, retries
    and a task the owner already edited, closed or deleted never produce a second one.
    No reminder or notification is set.
    """
    binding = _capture_binding(settings)
    if not binding:
        return None
    payload = capture["payload"]
    isrc = payload.get("isrc")
    checks = capture.get("no_match_checks") or []
    search = (
        f"ISRC {isrc} in market {settings.spotify_market}"
        if isrc
        else f"exact title and artist in market {settings.spotify_market}"
    )
    recognized = payload.get("recognized_at")
    notes = [
        "Shazam recognized this capture, but Music Sync found no exact Spotify recording for "
        "it, so it was not added. Music Sync checks daily up to seven times, then retains it as unavailable. It closes this task when a "
        "check finds it. To finish sooner, have an agent add the version you pick as a songs "
        "row (id = its ISRC, spotify_ids = [its track id], liked 0, first_seen now) with "
        "resolves_capture = the Capture ID below: Music Sync then adds it to New songs at this "
        "capture's listening time and closes this task.",
        f"Shazam: {payload.get('shazam_url')}",
        f"Apple Music ID: {payload.get('apple_music_id')}",
        f"ISRC: {isrc}" if isrc else "ISRC: none (no ISRC from Shazam)",
        f"Recognized: {recognized}"
        if recognized
        else f"Received by Music Sync: {capture.get('received_at')} (recognition time unknown)",
        f"Spotify searches: {len(checks)} ({search}): " + ", ".join(checks),
        f"Capture ID: {capture['capture_id']}",
    ]
    identity = json.dumps(
        [settings.workspace, capture["client_id"], capture["capture_id"]], separators=(",", ":")
    )
    row_id = uuid5(NAMESPACE_URL, "music-sync-capture-v1:" + identity).hex
    values = {
        **binding["defaults"],
        "title": f"Reconcile capture: {payload['title']} - {payload['artist']}",
        "due": today,
        "notes": "\n".join(notes),
    }
    col = binding["columns"]
    hub = Hub(settings.soma_hub_url.rstrip("/"), settings.soma_hub_token, http)
    hub.insert(binding["table"], {"id": row_id, **{col[k]: v for k, v in values.items()}})
    return row_id


def close_capture_task(settings, http, task_id, isrc, today, picked=False, unavailable=False):
    """Append the resolution and complete a still-open capture task; True when closed now.
    `picked`: the recording was the version someone picked for the capture."""
    binding = _capture_binding(settings)
    if not binding:
        return False
    col = binding["columns"]
    hub = Hub(settings.soma_hub_url.rstrip("/"), settings.soma_hub_token, http)
    for _ in range(5):
        row = _read(hub, binding, task_id)
        if (
            row is None
            or row.get("deleted_at")
            or row.get(col["status"]) not in binding["open_statuses"]
        ):
            return False  # the owner already resolved it
        note = (
            f"{today}: the version picked for it ({isrc}) was added to New songs at the"
            " capture's listening time."
            if picked
            else f"{today}: a later check found it on Spotify ({isrc}) and added it to the inbox."
        )
        if unavailable:
            note = f"{today}: unavailable after seven daily no-match checks; automatic retries stopped. Original capture metadata and search receipts are retained. No recording was fabricated."
        values = {
            col["notes"]: (row.get(col["notes"]) or "") + "\n" + note,
            # The task workflow (Reflex) stamps the close date on Completed.
            col["status"]: "Canceled"
            if unavailable
            else binding.get("completed_status", "Completed"),
            col.get("ai_completed", "ai_completed"): 1,
        }
        try:
            hub.patch(
                binding["table"], task_id, values, {k: row[k] for k in ("updated_at", "hub_at")}
            )
        except RevisionConflict:
            continue  # definitively not applied; re-read the owner's edit and retry
        return True
    raise HubError("task kept changing; the capture keeps it queued for another try")
