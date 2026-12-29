import copy
import json
import re

import httpx
import pytest

from core import archive, flags
from core.hub import HubError

CONFIG = {
    "table": "items",
    "title": "Review flags",
    "columns": {"title": "label", "status": "state", "notes": "body", "due": "due"},
    "defaults": {"status": "Open"},
    "open_statuses": ["Open", "Doing"],
}


class Server:
    def __init__(self):
        self.rows = {}
        self.writes = []
        self.lose = False
        self.race = None

    def handle(self, request):
        body = json.loads(request.content)
        assert request.url.host == "hub.test"
        if request.url.path == "/v1/rows/pull":
            rows = list(self.rows.values())
            for key, value in body.get("where", {}).items():
                rows = [r for r in rows if r.get(key) == value]
            return httpx.Response(200, json={"rows": rows, "next_cursor": None})
        self.writes.append(copy.deepcopy(body))
        if request.url.path == "/v1/rows/insert":
            row = body["rows"][0]
            if not re.fullmatch(
                r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", row.get("updated_at") or ""
            ):
                # The live hub's answer for a row without the writer's clock.
                return httpx.Response(
                    200,
                    json={
                        "inserted": [],
                        "existing": [],
                        "rejected": [{"id": row["id"], "col": "updated_at"}],
                    },
                )
            existed = row["id"] in self.rows
            self.rows.setdefault(
                row["id"], {**row, "updated_at": "r1", "hub_at": "h1", "deleted_at": None}
            )
            result = {
                "inserted": [] if existed else [row["id"]],
                "existing": [row["id"]] if existed else [],
                "rejected": [],
            }
        elif request.url.path == "/v1/rows/patch":
            row = self.rows[body["id"]]
            if self.race:
                fn, self.race = self.race, None
                fn(row)
            if body["expected_revision"] != {k: row[k] for k in ("updated_at", "hub_at")}:
                return httpx.Response(409, json={"error": "revision_conflict"})
            row.update(body["values"])
            row.update(
                updated_at="r" + str(len(self.writes) + 1), hub_at="h" + str(len(self.writes) + 1)
            )
            result = {"id": row["id"], "revision": {k: row[k] for k in ("updated_at", "hub_at")}}
        else:
            pytest.fail("unexpected mutation " + request.url.path)
        if self.lose:
            self.lose = False
            raise httpx.ReadTimeout("response lost", request=request)
        return httpx.Response(200, json=result)


@pytest.fixture
def setup(settings, monkeypatch):
    saved = {}
    monkeypatch.setattr(archive, "get", lambda settings, key: saved.get(key))
    monkeypatch.setattr(archive, "put", lambda settings, key, value: saved.__setitem__(key, value))
    server = Server()
    settings = settings.model_copy(update={"flags_task_config": CONFIG})
    with httpx.Client(transport=httpx.MockTransport(server.handle)) as client:
        yield settings, server, client, saved


def send(setup, values=None):
    settings, server, http, saved = setup
    return flags.file(settings, http, ["Flag A"] if values is None else values, [], "2026-01-01")


def existing(server, status="Open"):
    server.rows["adopted"] = {
        "id": "adopted",
        "label": "Review flags",
        "state": status,
        "body": "Existing notes",
        "due": "2026-01-01",
        "updated_at": "r1",
        "hub_at": "h1",
        "deleted_at": None,
    }


def test_adopts_open_task_and_appends_full_batch_once(setup):
    _, server, _, _ = setup
    existing(server)
    assert send(setup) == "adopted"
    assert send(setup) == "adopted"
    assert len(server.writes) == 1
    assert server.rows["adopted"]["body"].startswith("Existing notes\n")
    assert server.rows["adopted"]["body"].count("Flag A") == 1


def test_timeout_after_append_recovers_from_retained_marker(setup):
    _, server, _, _ = setup
    existing(server)
    server.lose = True
    with pytest.raises(HubError):
        send(setup)
    assert send(setup) == "adopted"
    assert len(server.writes) == 1 and server.rows["adopted"]["body"].count("Flag A") == 1


@pytest.mark.parametrize("values", [[], ["New flag"]])
def test_missing_binding_never_uses_another_destination(setup, values):
    settings, server, http, saved = setup
    unbound = settings.model_copy(update={"flags_task_config": None})
    if values:
        with pytest.raises(ValueError, match="Soma flag task binding"):
            flags.file(unbound, http, values, [], "2026-01-01")
    else:
        assert flags.file(unbound, http, [], [], "2026-01-01") is None
    assert not server.writes and not saved


def test_retained_batch_recovers_with_its_own_binding_after_configuration_is_removed(setup):
    settings, server, http, _ = setup
    existing(server)
    server.lose = True
    with pytest.raises(HubError):
        send(setup)
    unbound = settings.model_copy(update={"flags_task_config": None})

    assert flags.file(unbound, http, [], [], "2026-01-02") == "adopted"
    assert len(server.writes) == 1
    assert server.rows["adopted"]["body"].count("Flag A") == 1


def test_concurrent_notes_edit_is_merged_after_definitive_conflict(setup):
    _, server, _, _ = setup
    existing(server)
    server.race = lambda row: row.update(body="Human edit", updated_at="r2", hub_at="h2")
    send(setup)
    assert server.rows["adopted"]["body"].startswith("Human edit\n")
    assert server.rows["adopted"]["body"].count("Flag A") == 1


def test_new_batch_after_closure_creates_new_task_without_reopening_old(setup):
    _, server, _, _ = setup
    existing(server)
    send(setup)
    server.rows["adopted"]["state"] = "Done"
    result = send(setup, ["New flag"])
    assert result != "adopted" and len(server.rows) == 2
    assert server.rows["adopted"]["state"] == "Done"


def test_timeout_after_create_retries_same_identity_preserving_user_edit(setup):
    _, server, _, _ = setup
    server.lose = True
    with pytest.raises(HubError):
        send(setup)
    row = next(iter(server.rows.values()))
    row["body"] = "User replacement"
    row["state"] = "Done"
    assert send(setup) == row["id"]
    assert len(server.rows) == 1 and row["body"] == "User replacement"


def test_ambiguous_append_without_marker_fails_closed_on_newer_revision(setup):
    _, server, _, _ = setup
    existing(server)
    server.lose = True
    with pytest.raises(HubError):
        send(setup)
    server.rows["adopted"].update(body="User removed marker", updated_at="r9", hub_at="h9")
    with pytest.raises(RuntimeError, match="ambiguous"):
        send(setup)
    assert len(server.writes) == 1 and server.rows["adopted"]["body"] == "User removed marker"


def test_pending_batch_is_recovered_even_when_next_run_has_no_flags(setup):
    _, server, _, _ = setup
    existing(server)
    server.lose = True
    with pytest.raises(HubError):
        send(setup)
    assert send(setup, []) == "adopted"
    assert len(server.writes) == 1


def test_nonselected_project_flags_are_not_adopted(setup):
    settings, server, _, _ = setup
    settings.flags_task_config = {
        **CONFIG,
        "columns": {**CONFIG["columns"], "project_ids": "projects"},
        "defaults": {**CONFIG["defaults"], "project_ids": ["owned-project"]},
    }
    existing(server)
    server.rows["adopted"]["projects"] = '["other-project"]'
    result = send(setup)
    assert result != "adopted"
    assert server.rows["adopted"]["body"] == "Existing notes"


def test_multiple_open_candidates_fail_before_any_write(setup):
    _, server, _, saved = setup
    existing(server)
    server.rows["second"] = {**server.rows["adopted"], "id": "second"}
    with pytest.raises(RuntimeError, match="multiple open"):
        send(setup)
    assert not server.writes and saved == {}


REVIEW = {
    "id": "curation-unlike:USAAA2600001",
    "isrc": "USAAA2600001",
    "title": "Song",
    "playlists": ["curated list"],
    "reason": "unliked_while_curated",
    "before_ref": "raw/a",
    "after_ref": "raw/b",
    "prior_like_origin": "observed",
}


def test_review_exception_becomes_one_quiet_task_row(setup):
    from core.soma_flags import deliver_reviews

    settings, server, http, _ = setup
    first = deliver_reviews(settings, http, [REVIEW], "2026-10-09")
    server.rows[first[0]]["state"] = "Doing"  # the owner touched it
    again = deliver_reviews(settings, http, [REVIEW], "2026-10-10")
    assert first == again and len(server.rows) == 1
    row = server.rows[first[0]]
    assert row["label"].startswith("Music Sync review: Song")
    assert "curated list" in row["body"] and row["due"] == "2026-10-09"
    assert row["state"] == "Doing"
    assert deliver_reviews(settings, http, [], "2026-10-10") == []


def test_a_review_may_bring_its_own_title_and_notes(setup):
    from core.soma_flags import deliver_reviews

    settings, server, http, _ = setup
    item = {"id": "version:X", "isrc": "X", "task_title": "Use it?", "notes": "Longer."}
    (row_id,) = deliver_reviews(settings, http, [item], "2026-10-09")
    assert (server.rows[row_id]["label"], server.rows[row_id]["body"]) == ("Use it?", "Longer.")


CAPTURE = {
    "client_id": "client-1",
    "capture_id": "3d2ed84e-9413-4a4a-a7e1-c596201bf84d",
    "received_at": "2026-10-11T18:00:00.000Z",
    "no_match_checks": ["2026-10-11T18:00:05.000Z"],
    "payload": {
        "capture_id": "3d2ed84e-9413-4a4a-a7e1-c596201bf84d",
        "title": "Song",
        "artist": "Artist",
        "apple_music_id": "123",
        "shazam_url": "https://www.shazam.com/track/123/song",
        "isrc": "USAAA2600001",
        "recognized_at": "2026-10-11T13:59:58-04:00",
    },
}
CAPTURE_CONFIG = {
    **CONFIG,
    "columns": {**CONFIG["columns"], "ai_completed": "by_agent"},
}


def test_unmatched_capture_opens_one_quiet_task_and_a_later_match_closes_it(setup):
    from core.soma_flags import close_capture_task, open_capture_task

    settings, server, http, _ = setup
    settings = settings.model_copy(update={"capture_task_config": CAPTURE_CONFIG})
    task_id = open_capture_task(settings, http, CAPTURE, "2026-10-11")
    assert open_capture_task(settings, http, CAPTURE, "2026-10-12") == task_id
    assert len(server.rows) == 1
    row = server.rows[task_id]
    assert row["label"] == "Reconcile capture: Song - Artist"
    assert row["state"] == "Open" and row["due"] == "2026-10-11"
    for detail in (
        "https://www.shazam.com/track/123/song",
        "Apple Music ID: 123",
        "ISRC: USAAA2600001",
        "Recognized: 2026-10-11T13:59:58-04:00",
        "Spotify searches: 1",
        "ISRC USAAA2600001",
        "2026-10-11T18:00:05.000Z",
    ):
        assert detail in row["body"], detail
    assert not any("notif" in key for key in row), "no reminder or notification"

    assert close_capture_task(settings, http, task_id, "USAAA2600001", "2026-10-13") is True
    row = server.rows[task_id]
    assert row["state"] == "Completed" and row["by_agent"] == 1
    # The close date is the task workflow's (Reflex stamps it); the close never writes one.
    assert not {"completed_date", "closed_date"} & set(server.writes[-1]["values"])
    assert row["body"].endswith(
        "2026-10-13: a later check found it on Spotify (USAAA2600001) and added it to the inbox."
    )
    writes = len(server.writes)
    assert close_capture_task(settings, http, task_id, "USAAA2600001", "2026-10-14") is False
    assert len(server.writes) == writes, "a closed task is left alone"


def test_capture_task_keeps_an_owner_closed_task_and_falls_back_to_the_flags_binding(setup):
    from core.soma_flags import close_capture_task, open_capture_task

    settings, server, http, _ = setup  # only flags_task_config is set
    task_id = open_capture_task(
        settings, http, {**CAPTURE, "payload": {**CAPTURE["payload"], "isrc": None}}, "2026-10-11"
    )
    assert "no ISRC from Shazam" in server.rows[task_id]["body"]
    assert "exact title and artist" in server.rows[task_id]["body"]
    server.rows[task_id]["state"] = "Done by hand"
    writes = len(server.writes)
    assert close_capture_task(settings, http, task_id, "USAAA2600001", "2026-10-12") is False
    assert len(server.writes) == writes
    unbound = settings.model_copy(update={"flags_task_config": None, "capture_task_config": None})
    assert open_capture_task(unbound, http, CAPTURE, "2026-10-11") is None


def test_capture_task_binding_reads_its_own_setting_from_the_environment(settings, monkeypatch):
    monkeypatch.setenv("CAPTURE_TASK_CONFIG", json.dumps(CONFIG))
    fresh = type(settings)(**settings.model_dump(exclude={"capture_task_config"}))
    assert fresh.capture_task_config == CONFIG and fresh.flags_task_config is None


def test_renamed_hub_adopts_delivered_history_and_holds_undelivered_batches(setup):
    import gzip

    settings, server, http, saved = setup
    existing(server)
    send(setup)
    key = next(k for k in saved if k.startswith("music-sync/flag-tasks/"))

    def retained(mutate):
        state = json.loads(gzip.decompress(saved[key]))
        mutate(state)
        saved[key] = gzip.compress(json.dumps(state).encode())

    # The hub's URL changed (a rename) after every retained batch was delivered.
    retained(lambda s: s.update(endpoint="https://old-name.test"))
    assert flags.file(settings, http, ["Flag B"], [], "2026-01-02") == "adopted"
    assert server.rows["adopted"]["body"].count("Flag B") == 1
    state = json.loads(gzip.decompress(saved[key]))
    assert state["endpoint"] == settings.soma_hub_url.rstrip("/")
    # Undelivered work retained for another URL is never redirected.
    retained(
        lambda s: (
            s.update(endpoint="https://old-name.test"),
            next(iter(s["batches"].values())).update(delivered=False),
        )
    )
    with pytest.raises(ValueError, match="another hub"):
        flags.file(settings, http, ["Flag C"], [], "2026-01-03")


def test_a_capture_task_resolved_by_a_picked_version_says_so(setup):
    from core.soma_flags import close_capture_task, open_capture_task

    settings, server, http, _ = setup
    settings = settings.model_copy(update={"capture_task_config": CAPTURE_CONFIG})
    task_id = open_capture_task(settings, http, CAPTURE, "2026-10-11")
    assert "resolves_capture" in server.rows[task_id]["body"]  # how to finish it sooner
    assert close_capture_task(settings, http, task_id, "USAAA2600002", "2026-10-13", picked=True)
    assert server.rows[task_id]["body"].endswith(
        "2026-10-13: the version picked for it (USAAA2600002) was added to New songs at the"
        " capture's listening time."
    )


def test_exhausted_capture_is_canceled_with_original_notes_retained(setup):
    from core.soma_flags import close_capture_task, open_capture_task

    settings, server, http, _ = setup
    settings = settings.model_copy(update={"capture_task_config": CAPTURE_CONFIG})
    task_id = open_capture_task(settings, http, CAPTURE, "2026-10-11")
    notes = server.rows[task_id]["body"]
    assert close_capture_task(settings, http, task_id, None, "2026-10-20", unavailable=True)
    row = server.rows[task_id]
    assert row["state"] == "Canceled" and row["body"].startswith(notes)
    assert "retained" in row["body"] and "closed_date" not in server.writes[-1]["values"]


def test_compact_list_preserves_history_until_complete_observation(setup):
    import gzip

    settings, server, http, saved = setup
    existing(server)
    flags.file(settings, http, ["Flag A"], [], "2026-01-01", True, "raw/one")
    flags.file(settings, http, ["Flag A"], [], "2026-01-02", True, "raw/two")
    flags.file(settings, http, [], ["Read failed"], "2026-01-03", False)
    notes = server.rows["adopted"]["body"]
    assert notes.count("Flag A") == 1 and "Existing notes" in notes
    assert "2026-01-01" in notes and "2026-01-02" in notes and "raw/two" in notes
    assert "Read failed" in notes

    flags.file(settings, http, [], [], "2026-01-04", True, "raw/four")
    notes = server.rows["adopted"]["body"]
    assert "No active issues" in notes and "Flag A" not in notes and "Existing notes" in notes
    flags.file(settings, http, ["Flag A"], [], "2026-01-05", True, "raw/five")
    notes = server.rows["adopted"]["body"]
    assert "2026-01-05" in notes and "2026-01-01" not in notes
    state = json.loads(gzip.decompress(next(iter(saved.values()))))
    assert len(state["batches"]) == 5
    assert any(b.get("observation") == "raw/one" for b in state["batches"].values())


def test_compact_update_preserves_human_notes_after_revision_conflict(setup):
    settings, server, http, _ = setup
    existing(server)
    flags.file(settings, http, ["A"], [], "2026-01-01", True)
    server.race = lambda row: row.update(
        body=row["body"] + "\nHuman note", updated_at="race", hub_at="race"
    )
    flags.file(settings, http, ["B"], [], "2026-01-02", True)
    assert "Human note" in server.rows["adopted"]["body"]
    assert " - B" in server.rows["adopted"]["body"] or "- B " in server.rows["adopted"]["body"]


def test_same_day_partial_issue_reopens_after_complete_clear(setup):
    settings, server, http, _ = setup
    existing(server)
    flags.file(settings, http, [], ["Transient"], "2026-01-01", False)
    flags.file(settings, http, [], [], "2026-01-01", True, "raw/complete")
    assert "No active issues" in server.rows["adopted"]["body"]
    flags.file(settings, http, [], ["Transient"], "2026-01-01", False)
    assert "Transient" in server.rows["adopted"]["body"]


@pytest.mark.parametrize("closed", [False, True])
def test_uncertain_compact_update_recovers_after_the_task_was_edited(setup, closed):
    settings, server, http, _ = setup
    existing(server)
    server.lose = True
    with pytest.raises(HubError):
        flags.file(settings, http, ["Flag A"], [], "2026-01-01", False)
    # The write never reached the stored row, and the owner edited (or closed) it since.
    server.rows["adopted"].update(body="Owner note", updated_at="r9", hub_at="h9")
    if closed:
        server.rows["adopted"]["state"] = "Canceled"
    target = flags.file(settings, http, [], ["Read failed"], "2026-01-02", False)
    body = server.rows[target]["body"]
    assert body.count("Flag A") == 1 and body.count("Read failed") == 1
    assert "Owner note" in server.rows["adopted"]["body"]
    assert (target != "adopted") == closed
    if closed:
        assert server.rows["adopted"]["body"] == "Owner note" and len(server.rows) == 2
