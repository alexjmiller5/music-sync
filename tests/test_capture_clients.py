import gzip
import json
from datetime import datetime, timezone

import pytest

from core import capture_clients
from tests.gate_store import GateStore


CAPTURE_ID = "3d2ed84e-9413-4a4a-a7e1-c596201bf84d"
PAYLOAD = {
    "capture_id": CAPTURE_ID,
    "title": "Song",
    "artist": "Artist",
    "apple_music_id": "123",
    "shazam_url": "https://www.shazam.com/track/123/song",
}
SELECTED = {"id": "track", "external_ids": {"isrc": "USAAA2600001"}}


@pytest.fixture
def objects(monkeypatch):
    stored = {}
    store = GateStore(stored)
    monkeypatch.setattr(capture_clients.archive, "_shared", lambda settings: store)

    monkeypatch.setattr(capture_clients.archive, "get", lambda settings, key: stored.get(key))
    monkeypatch.setattr(
        capture_clients.archive, "put", lambda settings, key, value: stored.__setitem__(key, value)
    )
    monkeypatch.setattr(
        capture_clients.archive,
        "keys",
        lambda settings, prefix: sorted(key for key in stored if key.startswith(prefix)),
    )
    monkeypatch.setattr(
        capture_clients.archive, "delete", lambda settings, key: stored.pop(key, None)
    )
    return stored


NOW = datetime(2026, 10, 9, 22, 0, tzinfo=timezone.utc)


def receipt(objects, client="client-id", capture=CAPTURE_ID):
    return json.loads(
        gzip.decompress(objects[f"{capture_clients.RECEIPTS_PREFIX}/{client}/{capture}.json.gz"])
    )


def queued(objects):
    return [key for key in objects if key.startswith(capture_clients.QUEUE_PREFIX + "/")]


def spotify_429(retry_after="120", path="search"):
    import httpx

    response = httpx.Response(
        429,
        headers={"Retry-After": retry_after},
        request=httpx.Request(
            "GET" if path == "search" else "POST", f"https://api.spotify.com/v1/{path}"
        ),
    )
    return httpx.HTTPStatusError("429", request=response.request, response=response)


def test_accept_stores_the_capture_and_queues_it_without_touching_spotify(settings, objects):
    view = capture_clients.accept(settings, "client-id", PAYLOAD, NOW)

    assert view == {
        "capture_id": CAPTURE_ID,
        "status": "queued",
        "spotify_outcome": "not_added",
        "isrc": None,
        "title": "Song",
        "artist": "Artist",
        "retry_at": None,
        "reason": None,
        "task_id": None,
        "replacement": None,
    }
    state = receipt(objects)
    assert state["payload"] == PAYLOAD and state["status"] == "queued"
    assert state["received_at"] == "2026-10-09T22:00:00.000Z"
    assert queued(objects) == [f"{capture_clients.QUEUE_PREFIX}/client-id/{CAPTURE_ID}.json.gz"]
    assert capture_clients.status(settings, "client-id", CAPTURE_ID) == view
    assert capture_clients.status(settings, "other-client", CAPTURE_ID) is None


def test_accept_is_idempotent_and_refuses_a_changed_payload(settings, objects):
    first = capture_clients.accept(settings, "client-id", PAYLOAD, NOW)
    repeat = capture_clients.accept(settings, "client-id", PAYLOAD, NOW.replace(hour=23))

    assert repeat == first
    assert receipt(objects)["received_at"] == "2026-10-09T22:00:00.000Z", (
        "a retry keeps the first receipt time"
    )
    with pytest.raises(capture_clients.Conflict):
        capture_clients.accept(settings, "client-id", {**PAYLOAD, "title": "Other"}, NOW)
    with pytest.raises(capture_clients.InvalidRequest):
        capture_clients.accept(settings, "client-id", {**PAYLOAD, "capture_id": "bad"}, NOW)


def test_a_retry_restores_the_queue_entry_a_failed_write_left_out(settings, objects, monkeypatch):
    real_put = capture_clients.archive.put

    def marker_fails(settings, key, value):
        if key.startswith(capture_clients.QUEUE_PREFIX):
            raise RuntimeError("R2 unavailable")
        real_put(settings, key, value)

    monkeypatch.setattr(capture_clients.archive, "put", marker_fails)
    with pytest.raises(RuntimeError):
        capture_clients.accept(settings, "client-id", PAYLOAD, NOW)
    assert queued(objects) == [] and receipt(objects)["status"] == "queued"
    monkeypatch.setattr(capture_clients.archive, "put", real_put)
    assert capture_clients.accept(settings, "client-id", PAYLOAD, NOW)["status"] == "queued"
    assert queued(objects), "the client's retry puts the capture back in the queue"


def test_drain_delivers_queued_captures_in_arrival_order_and_records_the_outcome(settings, objects):
    later = "a4af8b79-a4c9-4b7a-a616-553021037845"
    capture_clients.accept(
        settings, "client-id", {**PAYLOAD, "capture_id": later}, NOW.replace(minute=5)
    )
    capture_clients.accept(settings, "client-id", PAYLOAD, NOW)
    order = []

    def step(client_id, payload, received_at):
        order.append((payload["capture_id"], received_at))
        return capture_clients.deliver(
            settings,
            client_id,
            payload,
            lambda p: SELECTED,
            lambda p, selected, record: {"ok": True, "message": "added", "isrc": "USAAA2600001"},
        )

    summary = capture_clients.drain(settings, step, NOW.replace(minute=10))

    assert order == [(CAPTURE_ID, "2026-10-09T22:00:00.000Z"), (later, "2026-10-09T22:05:00.000Z")]
    assert summary["added"] == 2 and queued(objects) == []
    view = capture_clients.status(settings, "client-id", CAPTURE_ID)
    assert view["status"] == "added" and view["spotify_outcome"] == "added"
    assert view["isrc"] == "USAAA2600001" and view["title"] == "Song"
    assert receipt(objects)["payload"] == PAYLOAD, (
        "the delivered receipt keeps the original capture"
    )
    assert (
        capture_clients.drain(settings, lambda *a: pytest.fail("delivered twice"), NOW)["processed"]
        == 0
    )


def test_no_exact_match_is_rechecked_daily_not_every_drain(settings, objects):
    capture_clients.accept(settings, "client-id", PAYLOAD, NOW)
    searches = []

    def step(client_id, payload, received_at):
        return capture_clients.deliver(
            settings,
            client_id,
            payload,
            lambda p: searches.append(1),
            lambda *a: pytest.fail("no selection reached Spotify"),
        )

    capture_clients.drain(settings, step, NOW)
    view = capture_clients.status(settings, "client-id", CAPTURE_ID)
    assert view["status"] == "not_added" and view["reason"] == "no_match"
    assert view["spotify_outcome"] == "not_added"
    assert view["retry_at"] == "2026-10-10T22:00:00.000Z"
    capture_clients.drain(settings, step, NOW.replace(hour=23))
    assert searches == [1], "rechecked once a day"
    capture_clients.drain(settings, step, datetime(2026, 10, 10, 22, 1, tzinfo=timezone.utc))
    assert searches == [1, 1]


class Tasks:
    def __init__(self):
        self.opened, self.closed, self.fail_close = [], [], False

    def open(self, client_id, state):
        self.opened.append((client_id, state["capture_id"], list(state["no_match_checks"])))
        return "task-1"

    def close(self, client_id, state):
        if self.fail_close:
            raise RuntimeError("hub unavailable")
        self.closed.append((client_id, state["capture_id"], state["task_id"], state["isrc"]))


def test_no_match_opens_one_reconcile_task_and_a_later_match_closes_it(settings, objects):
    capture_clients.accept(settings, "client-id", PAYLOAD, NOW)
    tasks = Tasks()
    found = False

    def step(client_id, payload, received_at):
        return capture_clients.deliver(
            settings,
            client_id,
            payload,
            lambda p: SELECTED if found else None,
            lambda p, selected, record: {"ok": True, "message": "added", "isrc": "USAAA2600001"},
        )

    capture_clients.drain(settings, step, NOW, tasks=tasks)
    assert tasks.opened == [("client-id", CAPTURE_ID, ["2026-10-09T22:00:00.000Z"])]
    view = capture_clients.status(settings, "client-id", CAPTURE_ID)
    assert view["status"] == "not_added" and view["task_id"] == "task-1"

    capture_clients.drain(
        settings, step, datetime(2026, 10, 10, 22, 1, tzinfo=timezone.utc), tasks=tasks
    )
    assert len(tasks.opened) == 1, "one task per capture"
    assert receipt(objects)["no_match_checks"] == [
        "2026-10-09T22:00:00.000Z",
        "2026-10-10T22:01:00.000Z",
    ]

    found = True
    tasks.fail_close = True
    later = datetime(2026, 10, 11, 22, 2, tzinfo=timezone.utc)
    capture_clients.drain(settings, step, later, tasks=tasks)
    view = capture_clients.status(settings, "client-id", CAPTURE_ID)
    assert view["status"] == "added" and view["task_id"] == "task-1"
    assert queued(objects), "the task still needs closing"
    tasks.fail_close = False
    capture_clients.drain(
        settings, step, datetime(2026, 10, 11, 23, 30, tzinfo=timezone.utc), tasks=tasks
    )
    assert tasks.closed == [("client-id", CAPTURE_ID, "task-1", "USAAA2600001")]
    assert queued(objects) == []
    capture_clients.drain(
        settings, step, datetime(2026, 10, 12, 23, 0, tzinfo=timezone.utc), tasks=tasks
    )
    assert len(tasks.closed) == 1


def test_task_creation_failure_keeps_the_capture_and_retries_on_the_next_check(settings, objects):
    capture_clients.accept(settings, "client-id", PAYLOAD, NOW)

    class Flaky(Tasks):
        def open(self, client_id, state):
            raise RuntimeError("hub unavailable")

    def step(client_id, payload, received_at):
        return capture_clients.deliver(
            settings, client_id, payload, lambda p: None, lambda *a: None
        )

    capture_clients.drain(settings, step, NOW, tasks=Flaky())
    view = capture_clients.status(settings, "client-id", CAPTURE_ID)
    assert view["status"] == "not_added" and view["task_id"] is None
    tasks = Tasks()
    capture_clients.drain(
        settings, step, datetime(2026, 10, 10, 22, 1, tzinfo=timezone.utc), tasks=tasks
    )
    assert capture_clients.status(settings, "client-id", CAPTURE_ID)["task_id"] == "task-1"


@pytest.mark.parametrize(
    "path,whole_queue", [("playlists/IN/items", True), ("search", False), ("me/library", False)]
)
def test_only_a_limit_on_playlist_adds_holds_the_whole_queue(settings, objects, path, whole_queue):
    capture_clients.accept(settings, "client-id", PAYLOAD, NOW)
    capture_clients.accept(
        settings,
        "client-id",
        {**PAYLOAD, "capture_id": "a4af8b79-a4c9-4b7a-a616-553021037845"},
        NOW,
    )
    attempts = []

    def throttled(client_id, payload, received_at):
        attempts.append(payload["capture_id"])

        def select(p):
            raise spotify_429("120", path)

        return capture_clients.deliver(settings, client_id, payload, select, lambda *a: None)

    capture_clients.drain(settings, throttled, NOW)
    first = 1 if whole_queue else 2
    assert len(attempts) == first
    view = capture_clients.status(settings, "client-id", attempts[0])
    assert view["status"] == "queued" and view["retry_at"] == "2026-10-09T22:02:00.000Z"
    assert view["spotify_outcome"] == "not_added"
    capture_clients.drain(settings, throttled, NOW.replace(minute=1))
    assert len(attempts) == first, "nothing calls Spotify before its Retry-After"
    capture_clients.drain(settings, throttled, NOW.replace(minute=3))
    assert len(attempts) == 2 * first


def test_failures_back_off_and_an_add_already_made_is_reported_added(settings, objects):
    capture_clients.accept(settings, "client-id", PAYLOAD, NOW)

    def add_then_catalog_fails(client_id, payload, received_at):
        def perform(p, selected, record):
            record("unknown")
            record("added")
            raise RuntimeError("catalog unavailable")

        return capture_clients.deliver(settings, client_id, payload, lambda p: SELECTED, perform)

    capture_clients.drain(settings, add_then_catalog_fails, NOW)
    view = capture_clients.status(settings, "client-id", CAPTURE_ID)
    assert view["status"] == "added" and view["spotify_outcome"] == "added"
    assert view["retry_at"] is None
    assert receipt(objects)["retry_at"] == "2026-10-09T22:01:00.000Z", (
        "catalog maintenance retries after a minute"
    )
    assert queued(objects), "the capture stays queued until its catalog writes finish"
    capture_clients.drain(settings, add_then_catalog_fails, NOW.replace(minute=2))
    assert receipt(objects)["retry_at"] == "2026-10-09T22:04:00.000Z", "then backs off"


def test_revoked_client_capture_is_rejected_and_leaves_the_queue(settings, objects):
    capture_clients.accept(settings, "client-id", PAYLOAD, NOW)

    def revoked(client_id, payload, received_at):
        raise capture_clients.Unauthorized

    capture_clients.drain(settings, revoked, NOW)
    assert capture_clients.status(settings, "client-id", CAPTURE_ID)["status"] == "rejected"
    assert queued(objects) == []


def test_receipt_from_before_queueing_is_queued_with_its_selection_and_outcome(settings, objects):
    key = f"{capture_clients.RECEIPTS_PREFIX}/client-id/{CAPTURE_ID}.json.gz"
    objects[key] = gzip.compress(
        json.dumps(
            {
                "capture_id": CAPTURE_ID,
                "payload_hash": capture_clients._payload_hash(PAYLOAD),
                "selected_track": SELECTED,
                "spotify_outcome": "unknown",
            }
        ).encode()
    )

    view = capture_clients.accept(settings, "client-id", PAYLOAD, NOW)

    assert view["status"] == "queued" and view["spotify_outcome"] == "unknown"
    state = receipt(objects)
    assert state["selected_track"] == SELECTED and state["payload"] == PAYLOAD
    assert queued(objects)
    done = {"capture_id": CAPTURE_ID, "payload_hash": state["payload_hash"], "isrc": "USAAA2600001"}
    objects[key] = gzip.compress(json.dumps(done).encode())
    assert capture_clients.accept(settings, "client-id", PAYLOAD, NOW)["status"] == "added"


def test_issued_tokens_are_independent_hashed_and_independently_revocable(settings, objects):
    first = capture_clients.issue(settings, "phone")
    second = capture_clients.issue(settings, "replacement phone")

    assert first["token"] != second["token"]
    registry = json.loads(gzip.decompress(objects[capture_clients.CLIENTS_KEY]))
    serialized = json.dumps(registry)
    assert first["token"] not in serialized and second["token"] not in serialized
    assert capture_clients.authenticate(settings, first["token"]) == first["client_id"]
    assert capture_clients.authenticate(settings, second["token"]) == second["client_id"]

    assert capture_clients.revoke(settings, first["client_id"]) is True
    with pytest.raises(capture_clients.Unauthorized):
        capture_clients.authenticate(settings, first["token"])
    assert capture_clients.authenticate(settings, second["token"]) == second["client_id"]


@pytest.mark.parametrize("token", [None, "", "not-a-token"])
def test_missing_or_invalid_token_is_unauthorized(settings, objects, token):
    with pytest.raises(capture_clients.Unauthorized):
        capture_clients.authenticate(settings, token)


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {**PAYLOAD, "capture_id": "not-a-uuid"},
        {**PAYLOAD, "title": ""},
        {**PAYLOAD, "artist": 4},
        {**PAYLOAD, "extra": True},
        {key: value for key, value in PAYLOAD.items() if key != "shazam_url"},
        {**PAYLOAD, "isrc": "bad"},
        {**PAYLOAD, "isrc": None},
    ],
)
def test_malformed_capture_body_is_rejected_before_capture(settings, objects, payload):
    with pytest.raises(capture_clients.InvalidRequest):
        capture_clients.deliver(
            settings,
            "client-id",
            payload,
            lambda request: pytest.fail("malformed body reached selection"),
            lambda request, selected, record: pytest.fail("malformed body reached capture"),
        )


def test_optional_isrc_is_normalized_and_part_of_replay_identity(settings, objects):
    payload = {**PAYLOAD, "isrc": "us-aaa-26-00001"}
    try:
        validated = capture_clients.validate_payload(payload)
    except capture_clients.InvalidRequest:
        validated = None
    assert validated == {**PAYLOAD, "isrc": "USAAA2600001"}

    capture_clients.deliver(
        settings,
        "client-id",
        payload,
        lambda request: SELECTED,
        lambda request, selected, record: {"ok": True, "isrc": "USAAA2600001"},
    )
    with pytest.raises(capture_clients.Conflict):
        capture_clients.deliver(
            settings,
            "client-id",
            PAYLOAD,
            lambda request: pytest.fail("changed replay repeated selection"),
            lambda request, selected, record: pytest.fail("changed replay reached capture"),
        )


def test_success_is_receipted_and_replayed_without_recapture(settings, objects):
    calls = []

    def perform(payload, selected, record):
        calls.append(payload)
        assert selected == SELECTED
        return {"ok": True, "message": "added", "isrc": "USAAA2600001"}

    first = capture_clients.deliver(
        settings, "client-id", PAYLOAD, lambda payload: SELECTED, perform
    )
    replay = capture_clients.deliver(
        settings,
        "client-id",
        PAYLOAD,
        lambda payload: pytest.fail("receipt replay repeated selection"),
        perform,
    )

    expected = {
        "ok": True,
        "capture_id": CAPTURE_ID,
        "isrc": "USAAA2600001",
        "spotify_outcome": "added",
    }
    assert first == expected and replay == expected
    assert calls == [PAYLOAD]
    receipt = json.loads(
        gzip.decompress(
            objects[f"{capture_clients.RECEIPTS_PREFIX}/client-id/{CAPTURE_ID}.json.gz"]
        )
    )
    assert receipt["capture_id"] == CAPTURE_ID and receipt["isrc"] == "USAAA2600001"


def test_reusing_capture_id_with_changed_payload_is_a_conflict(settings, objects):
    capture_clients.deliver(
        settings,
        "client-id",
        PAYLOAD,
        lambda payload: SELECTED,
        lambda payload, selected, record: {"ok": True, "isrc": "USAAA2600001"},
    )

    with pytest.raises(capture_clients.Conflict):
        capture_clients.deliver(
            settings,
            "client-id",
            {**PAYLOAD, "title": "Different song"},
            lambda payload: pytest.fail("conflicting replay repeated selection"),
            lambda payload, selected, record: pytest.fail("conflicting replay reached capture"),
        )


def test_failed_capture_is_not_acknowledged_and_keeps_selection(settings, objects):
    result = capture_clients.deliver(
        settings,
        "client-id",
        PAYLOAD,
        lambda payload: SELECTED,
        lambda payload, selected, record: {"ok": False, "message": "no match", "isrc": None},
    )

    assert result == {
        "ok": False,
        "message": "no match",
        "isrc": None,
        "capture_id": CAPTURE_ID,
        "spotify_outcome": "not_added",
    }
    state = json.loads(
        gzip.decompress(
            objects[f"{capture_clients.RECEIPTS_PREFIX}/client-id/{CAPTURE_ID}.json.gz"]
        )
    )
    assert state["selected_track"] == SELECTED and "isrc" not in state


def test_receipt_persistence_failure_never_acknowledges_success(settings, objects, monkeypatch):
    def fail_receipt(settings, key, value):
        decoded = json.loads(gzip.decompress(value))
        if key.startswith(capture_clients.RECEIPTS_PREFIX) and "isrc" in decoded:
            raise RuntimeError("R2 unavailable")
        objects[key] = value

    monkeypatch.setattr(capture_clients.archive, "put", fail_receipt)
    with pytest.raises(capture_clients.DeliveryFailure) as failure:
        capture_clients.deliver(
            settings,
            "client-id",
            PAYLOAD,
            lambda payload: SELECTED,
            lambda payload, selected, record: {"ok": True, "isrc": "USAAA2600001"},
        )
    assert failure.value.outcome == "added"
    assert str(failure.value.__cause__) == "R2 unavailable"
    state = json.loads(
        gzip.decompress(
            objects[f"{capture_clients.RECEIPTS_PREFIX}/client-id/{CAPTURE_ID}.json.gz"]
        )
    )
    assert state["selected_track"] == SELECTED and "isrc" not in state


def test_enrollment_link_keeps_the_token_in_the_fragment():
    from urllib.parse import parse_qs, urlsplit

    link = capture_clients.enrollment_link(
        "https://ws--capture-enroll.modal.run", "https://ws--capture-consumer.modal.run", "t/k+="
    )
    parts = urlsplit(link)
    assert parts.query == ""
    assert parse_qs(parts.fragment) == {
        "url": ["https://ws--capture-consumer.modal.run"],
        "token": ["t/k+="],
    }


def test_enroll_page_hands_the_fragment_to_the_app_scheme():
    from core.enroll_page import ENROLL_PAGE

    assert "offlineshazam://enroll?" in ENROLL_PAGE
    assert "location.hash" in ENROLL_PAGE


def test_clients_are_bound_to_a_workspace(settings, objects):
    friend = capture_clients.issue(settings, "friend phone", workspace="friend")
    mine = capture_clients.issue(settings, "my phone")
    assert capture_clients.client_workspace(settings, friend["client_id"]) == "friend"
    assert capture_clients.client_workspace(settings, mine["client_id"]) == "default"


@pytest.mark.parametrize("value", ["bad", "2026-09-01T12:00:00", "", None])
def test_recognition_time_rejects_unknown_or_naive_input(value):
    with pytest.raises(capture_clients.InvalidRequest):
        capture_clients.validate_payload({**PAYLOAD, "recognized_at": value})


def test_recognition_time_retains_source_offset_and_precision():
    value = "2026-09-01T08:12:34.123456-04:00"
    assert (
        capture_clients.validate_payload({**PAYLOAD, "recognized_at": value})["recognized_at"]
        == value
    )


def test_a_capture_someone_picked_a_version_for_is_checked_now_not_tomorrow(settings, objects):
    capture_clients.accept(settings, "client-id", PAYLOAD, NOW)
    picked = False

    class Picking(Tasks):
        def resolved(self, client_id, state):
            return picked

    tasks, selections = Picking(), []

    def step(client_id, payload, received_at):
        return capture_clients.deliver(
            settings,
            client_id,
            payload,
            lambda p: selections.append(1) or (SELECTED if picked else None),
            lambda p, selected, record: {"ok": True, "message": "added", "isrc": "USAAA2600001"},
        )

    capture_clients.drain(settings, step, NOW, tasks=tasks)
    capture_clients.drain(settings, step, NOW.replace(hour=23), tasks=tasks)
    assert selections == [1], "an unresolved no-match still waits for its daily recheck"
    picked = True
    capture_clients.drain(settings, step, NOW.replace(hour=23, minute=30), tasks=tasks)
    assert selections == [1, 1]
    assert capture_clients.status(settings, "client-id", CAPTURE_ID)["status"] == "added"


def test_a_pick_that_does_not_match_is_tried_once_not_every_drain(settings, objects):
    from datetime import timedelta

    capture_clients.accept(settings, "client-id", PAYLOAD, NOW)
    pick = None

    class Picking(Tasks):
        def resolved(self, client_id, state):
            return pick

    calls = []

    def step(*args):
        calls.append(1)
        return {"ok": False, "reason": "no_match"}

    capture_clients.drain(settings, step, NOW, tasks=Picking())
    pick = "USAAA2600009"  # a pick Spotify refuses (another ISRC)
    for minute in range(1, 20):
        capture_clients.drain(settings, step, NOW + timedelta(minutes=minute), tasks=Picking())
    assert calls == [1, 1], "a refused pick is rechecked once, then waits for the daily check"
    state = receipt(objects)
    assert len(state["no_match_checks"]) == 1 and state["reason"] == "no_match"
    pick = "USAAA2600010"  # a new pick is tried at once
    capture_clients.drain(settings, step, NOW + timedelta(minutes=30), tasks=Picking())
    assert calls == [1, 1, 1]


def test_unavailable_capture_stops_after_seven_daily_checks_without_losing_metadata(
    settings, objects
):
    from datetime import timedelta

    capture_clients.accept(settings, "client-id", PAYLOAD, NOW)
    calls = []
    for day in range(9):
        capture_clients.drain(
            settings,
            lambda *args: calls.append(day) or {"ok": False, "reason": "no_match"},
            NOW + timedelta(days=day),
        )
    state = receipt(objects)
    assert calls == list(range(7))
    assert state["reason"] == "unavailable" and state["retry_at"] is None
    assert state["payload"] == PAYLOAD and len(state["no_match_checks"]) == 7
    assert "isrc" not in state and queued(objects) == []
    assert capture_clients.accept(settings, "client-id", PAYLOAD, NOW)["reason"] == "unavailable"
    assert queued(objects) == [], "a repeated client POST must not restart exhausted searches"


def test_existing_exhausted_capture_retries_task_retirement_without_spotify(settings, objects):
    capture_clients.accept(settings, "client-id", PAYLOAD, NOW)
    key = capture_clients._receipt_key("client-id", CAPTURE_ID)
    state = receipt(objects)
    state.update(no_match_checks=["2026-10-01T00:00:00.000Z"] * 8, task_id="task-1")
    capture_clients._save(settings, key, state)
    retired = []

    class Retirement:
        def unavailable(self, client_id, state):
            retired.append(state["reason"])
            if len(retired) == 1:
                raise RuntimeError("hub unavailable")

    from datetime import timedelta

    for moment in (NOW, NOW + timedelta(days=1)):
        capture_clients.drain(
            settings,
            lambda *args: pytest.fail("exhausted capture searched Spotify"),
            moment,
            tasks=Retirement(),
        )
    assert retired == ["unavailable", "unavailable"]
    assert receipt(objects)["task_closed"] is True and queued(objects) == []


def test_already_exhausted_capture_retires_before_its_old_daily_timer(settings, objects):
    from datetime import timedelta

    capture_clients.accept(settings, "client-id", PAYLOAD, NOW)
    key = capture_clients._receipt_key("client-id", CAPTURE_ID)
    state = receipt(objects)
    state.update(
        status="not_added",
        reason="no_match",
        no_match_checks=["2026-10-01T00:00:00.000Z"] * 8,
        retry_at=capture_clients._iso(NOW + timedelta(days=1)),
    )
    capture_clients._save(settings, key, state)
    result = capture_clients.drain(
        settings, lambda *args: pytest.fail("exhausted capture searched Spotify"), NOW
    )
    assert result["processed"] == 1
    assert receipt(objects)["reason"] == "unavailable"
    assert receipt(objects)["retry_at"] is None and queued(objects) == []


def test_later_provider_cooldown_is_never_shortened(settings, monkeypatch):
    import gzip
    import json
    from datetime import datetime, timezone

    import httpx
    from core import archive, capture_clients

    held = "2030-01-02T00:00:00.000Z"
    objects = {
        capture_clients.SPOTIFY_GATE_KEY: gzip.compress(json.dumps({"retry_at": held}).encode())
    }
    store = GateStore(objects)
    monkeypatch.setattr(archive, "_shared", lambda s: store)
    monkeypatch.setattr(archive, "get", lambda s, key: objects.get(key))
    monkeypatch.setattr(archive, "put", lambda s, key, value: objects.__setitem__(key, value))
    response = httpx.Response(
        429,
        headers={"Retry-After": "10"},
        request=httpx.Request("GET", "https://api.spotify.com/v1/me"),
    )
    exc = httpx.HTTPStatusError("limited", request=response.request, response=response)
    assert (
        capture_clients.defer_spotify(settings, exc, datetime(2030, 1, 1, tzinfo=timezone.utc))
        == held
    )
    assert json.loads(gzip.decompress(objects[capture_clients.SPOTIFY_GATE_KEY])) == {
        "retry_at": held
    }


def test_delivery_failure_logs_cause_without_payload(settings, objects, capsys):
    from core.hub import HubError

    capture_clients.accept(settings, "client-id", PAYLOAD, NOW)

    def fail(*args):
        raise capture_clients.DeliveryFailure(CAPTURE_ID, "added") from HubError(
            "D1 DB is overloaded; private response body",
            category="http",
            status=500,
            route="/v1/rows/insert",
        )

    capture_clients.drain(settings, fail, NOW)
    output = capsys.readouterr().out
    assert "capture_delivery_failed" in output
    assert "HubError" in output
    assert "500" in output
    assert "/v1/rows/insert" in output
    assert "overloaded=True" in output
    assert "private response body" not in output


@pytest.mark.parametrize("service", ["hub", "spotify", "other"])
def test_delivery_http_failure_logs_only_status_and_service(settings, objects, capsys, service):
    import httpx

    capture_clients.accept(settings, "client-id", PAYLOAD, NOW)
    base = {
        "hub": settings.soma_hub_url,
        "spotify": "https://api.spotify.com",
        "other": "https://unknown.example",
    }[service]
    request = httpx.Request("GET", base.rstrip("/") + "/private-record?token=private-query")
    response = httpx.Response(502, request=request, text="private response body")

    def fail(*args):
        raise capture_clients.DeliveryFailure(CAPTURE_ID, "added") from httpx.HTTPStatusError(
            "private exception details", request=request, response=response
        )

    capture_clients.drain(settings, fail, NOW)
    output = capsys.readouterr().out
    assert "status=502" in output
    assert f"service={service}" in output
    for private in (
        "private-record",
        "private-query",
        "private response body",
        "private exception details",
        "unknown.example",
    ):
        assert private not in output
    assert receipt(objects)["attempts"] == 1


def test_spotify_ack_timing_is_logged_without_capture_payload(
    settings, objects, capsys, monkeypatch
):
    capture_clients.accept(settings, "client-id", PAYLOAD, NOW)
    monkeypatch.setattr(capture_clients.time, "monotonic", iter([10.0, 10.25]).__next__)

    def perform(payload, selected, record):
        record("unknown")
        record("added")
        return {"ok": True, "isrc": SELECTED["external_ids"]["isrc"]}

    capture_clients.deliver(settings, "client-id", PAYLOAD, lambda body: SELECTED, perform)
    output = capsys.readouterr().out
    assert "capture_spotify_confirmed" in output and "delivery_seconds=0.25" in output
    assert "receipt_age_seconds=" in output
    for private in (PAYLOAD["title"], PAYLOAD["artist"], PAYLOAD["shazam_url"], CAPTURE_ID):
        assert private not in output


@pytest.mark.parametrize("found", [True, False])
def test_opted_in_novel_shazam_like_recovers_only_from_positive_evidence(settings, objects, found):
    settings.shazam_auto_like_since = "2026-10-09T00:00:00Z"
    capture_clients.accept(settings, "client-id", PAYLOAD, NOW)
    uri = "spotify:track:track"
    calls = []

    def perform(payload, selected, record):
        record("added", new_like_uri=uri)
        return {"ok": True, "isrc": "USAAA2600001"}

    def auto_like(track_uri, isrc, attempted):
        calls.append((track_uri, isrc, attempted))
        if not attempted:
            assert receipt(objects)["auto_like"]["state"] == "attempted"
            raise TimeoutError("ambiguous like")
        return found

    def deliver():
        return capture_clients.deliver(
            settings, "client-id", PAYLOAD, lambda p: SELECTED, perform, auto_like=auto_like
        )

    with pytest.raises(capture_clients.DeliveryFailure):
        deliver()
    assert receipt(objects)["spotify_outcome"] == "added"
    assert deliver()["ok"] is True and deliver()["ok"] is True
    assert calls == [(uri, "USAAA2600001", False), (uri, "USAAA2600001", True)]
    assert receipt(objects)["auto_like"]["state"] == ("confirmed" if found else "review")


@pytest.mark.parametrize(
    ("activation", "new_like_uri"),
    [
        (None, "spotify:track:track"),
        ("2026-10-10T00:00:00Z", "spotify:track:track"),
        ("2026-10-09T00:00:00Z", None),
    ],
)
def test_disabled_old_or_already_delivered_shazam_does_not_like(
    settings, objects, activation, new_like_uri
):
    settings.shazam_auto_like_since = activation
    capture_clients.accept(settings, "client-id", PAYLOAD, NOW)

    def perform(payload, selected, record):
        record("added", new_like_uri=new_like_uri)
        return {"ok": True, "isrc": "USAAA2600001"}

    assert capture_clients.deliver(
        settings,
        "client-id",
        PAYLOAD,
        lambda p: SELECTED,
        perform,
        auto_like=lambda *a: pytest.fail("ineligible capture reached like"),
    )["ok"]
    assert "auto_like" not in receipt(objects)


def test_shazam_like_uses_authoritative_save_time_for_catalog(settings, monkeypatch):
    from core import hub, spotify_client

    sent = []
    uri = "spotify:track:track"
    actual = "2026-10-09T22:00:03Z"
    exact = {"uri": uri, "external_ids": {"isrc": "USAAA2600001"}}

    class Spotify:
        def like(self, uris):
            sent.append(tuple(uris))

        def get_recent_likes(self, market):
            return {"items": [{"track": exact, "added_at": actual}]}

    class Hub:
        def push(self, table, rows):
            sent.append((table, rows))

    monkeypatch.setattr(spotify_client, "SpotifyClient", lambda *a, **kw: Spotify())
    monkeypatch.setattr(hub, "Hub", lambda *a: Hub())
    assert capture_clients.save_shazam_like(settings, uri, "USAAA2600001", attempted=False)
    assert sent == [
        (uri,),
        ("songs", [{"id": "USAAA2600001", "liked": 1, "liked_at": actual}]),
    ]
    sent.clear()
    assert capture_clients.save_shazam_like(settings, uri, "USAAA2600001", attempted=True)
    assert sent == [("songs", [{"id": "USAAA2600001", "liked": 1, "liked_at": actual}])]
    assert not capture_clients.save_shazam_like(settings, uri, "USAAA2600002", attempted=True)


PICK = {
    "id": "pick",
    "name": "Song (Live)",
    "artists": [{"name": "Artist"}, {"name": "Guest"}],
    "external_ids": {"isrc": "USAAA2600002"},
}


class PickTasks(Tasks):
    pick = None

    def resolved(self, client_id, state):
        return self.pick

    def unavailable(self, client_id, state):
        pass


def pick_step(settings, tasks, refuse=False):
    def step(client_id, payload, received_at):
        return capture_clients.deliver(
            settings,
            client_id,
            payload,
            lambda p: PICK if tasks.pick and not refuse else None,
            lambda p, selected, record: {"ok": True, "isrc": selected["external_ids"]["isrc"]},
        )

    return step


def test_a_capture_added_from_a_picked_version_reports_the_replacement(settings, objects):
    capture_clients.accept(settings, "client-id", PAYLOAD, NOW)
    tasks = PickTasks()
    capture_clients.drain(settings, pick_step(settings, tasks), NOW, tasks=tasks)
    assert capture_clients.status(settings, "client-id", CAPTURE_ID)["replacement"] is None
    tasks.pick = "USAAA2600002"
    capture_clients.drain(settings, pick_step(settings, tasks), NOW, tasks=tasks)
    view = capture_clients.status(settings, "client-id", CAPTURE_ID)
    assert view["status"] == "added"
    assert view["replacement"] == {"title": "Song (Live)", "artist": "Artist, Guest"}


def test_an_ordinary_later_match_is_not_a_replacement(settings, objects):
    capture_clients.accept(settings, "client-id", PAYLOAD, NOW)
    tasks, found = Tasks(), []

    def step(client_id, payload, received_at):
        return capture_clients.deliver(
            settings,
            client_id,
            payload,
            lambda p: PICK if found else None,
            lambda p, selected, record: {"ok": True, "isrc": "USAAA2600002"},
        )

    capture_clients.drain(settings, step, NOW, tasks=tasks)
    found.append(1)
    capture_clients.drain(settings, step, NOW.replace(year=2027), tasks=tasks)
    view = capture_clients.status(settings, "client-id", CAPTURE_ID)
    assert view["status"] == "added" and view["replacement"] is None


def exhaust(settings, tasks):
    from datetime import timedelta

    capture_clients.accept(settings, "client-id", PAYLOAD, NOW)
    for day in range(7):
        capture_clients.drain(
            settings, pick_step(settings, tasks), NOW + timedelta(days=day), tasks=tasks
        )
    return NOW + timedelta(days=30)


def test_a_version_picked_after_the_search_was_given_up_is_still_delivered(settings, objects):
    tasks = PickTasks()
    later = exhaust(settings, tasks)
    assert queued(objects) == [] and receipt(objects)["reason"] == "unavailable"
    assert capture_clients.requeue_picked(settings, {"another-capture": "X"}) == 0
    assert queued(objects) == []
    tasks.pick = "USAAA2600002"
    assert capture_clients.requeue_picked(settings, {CAPTURE_ID: tasks.pick}) == 1
    capture_clients.drain(settings, pick_step(settings, tasks), later, tasks=tasks)
    view = capture_clients.status(settings, "client-id", CAPTURE_ID)
    assert view["status"] == "added" and view["replacement"]["title"] == "Song (Live)"
    assert queued(objects) == []
    assert capture_clients.requeue_picked(settings, {CAPTURE_ID: tasks.pick}) == 0


def test_a_late_pick_spotify_refuses_is_tried_once(settings, objects):
    tasks = PickTasks()
    later = exhaust(settings, tasks)
    tasks.pick = "USAAA2600009"
    assert capture_clients.requeue_picked(settings, {CAPTURE_ID: tasks.pick}) == 1
    capture_clients.drain(settings, pick_step(settings, tasks, refuse=True), later, tasks=tasks)
    assert queued(objects) == [] and receipt(objects)["reason"] == "unavailable"
    assert capture_clients.requeue_picked(settings, {CAPTURE_ID: tasks.pick}) == 0
    assert capture_clients.requeue_picked(settings, {CAPTURE_ID: "USAAA2600010"}) == 1


def test_a_pick_delivered_before_replacements_were_recorded_is_named_afterwards(settings, objects):
    tasks = PickTasks()
    later = exhaust(settings, tasks)
    tasks.pick = "USAAA2600002"
    capture_clients.requeue_picked(settings, {CAPTURE_ID: tasks.pick})
    capture_clients.drain(settings, pick_step(settings, tasks), later, tasks=tasks)
    key = capture_clients._receipt_key("client-id", CAPTURE_ID)
    old = {k: v for k, v in receipt(objects).items() if k not in ("picked", "added_track")}
    capture_clients._save(settings, key, old)
    assert capture_clients.status(settings, "client-id", CAPTURE_ID)["replacement"] is None
    named = {CAPTURE_ID: {"title": "Song (Live)", "artist": "Artist"}}
    assert capture_clients.requeue_picked(settings, {CAPTURE_ID: "USAAA2600009"}, named) == 0
    assert capture_clients.status(settings, "client-id", CAPTURE_ID)["replacement"] is None
    assert capture_clients.requeue_picked(settings, {CAPTURE_ID: tasks.pick}, named) == 0
    assert (
        capture_clients.status(settings, "client-id", CAPTURE_ID)["replacement"]
        == named[CAPTURE_ID]
    )
    assert queued(objects) == []
