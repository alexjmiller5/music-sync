"""Healthchecks pings: when a check goes down, when it clears, and what the email says."""

from datetime import datetime, timezone

import httpx
import pytest

from core import alerts, quota

NOW = datetime(2026, 12, 26, 12, tzinfo=timezone.utc)
URLS = {name: f"https://hc.test/{name}" for name in alerts.CHECKS}


class Pings:
    def __init__(self):
        self.seen, self.release = [], {"tag_name": "v1", "html_url": "https://github.test/v1"}

    def post(self, url, content=b"", timeout=None):
        self.seen.append((url.removeprefix("https://hc.test/"), content.decode()))

    def get(self, url, headers=None, timeout=None):
        return httpx.Response(200, json=self.release)

    def take(self):
        seen, self.seen = self.seen, []
        return seen


@pytest.fixture
def alerting(settings):
    return settings.model_copy(update={"healthchecks": URLS}), Pings()


def test_an_event_check_goes_down_on_the_third_failure_in_a_row_and_clears_once(alerting):
    settings, http = alerting
    for _ in range(2):
        alerts.fail("soma", "likes: category=rejected rule=required col=updated_at")
        alerts.flush(settings, http=http)
    assert http.take() == []
    alerts.fail("soma", "likes: category=rejected rule=required col=updated_at")
    alerts.flush(settings, http=http)
    [(path, body)] = http.take()
    assert path == "soma/fail"
    assert body.startswith("What broke: Soma keeps refusing")
    assert body.endswith("Detail: likes: category=rejected rule=required col=updated_at")
    alerts.ok("soma")
    alerts.flush(settings, http=http)
    assert http.take() == [("soma", "")]
    alerts.ok("soma")
    alerts.flush(settings, http=http)
    assert http.take() == [], "a healthy event check stays quiet"


def test_a_success_between_failures_starts_the_count_again(alerting):
    settings, http = alerting
    for note in ("fail", "fail", "ok", "fail", "fail"):
        alerts.ok("capture") if note == "ok" else alerts.fail("capture", "error=HubError")
        alerts.flush(settings, http=http)
    assert http.take() == []


def test_a_failure_outranks_a_success_noted_in_the_same_run(alerting):
    settings, http = alerting
    alerts.ok("signin")
    alerts.fail("signin", "the Spotify browser session has ended (read)")
    alerts.ok("signin")
    alerts.flush(settings, http=http)
    assert [path for path, _ in http.take()] == ["signin/fail"]


def test_a_heartbeat_is_pinged_on_every_good_run(alerting):
    settings, http = alerting
    for _ in range(2):
        alerts.ok("live")
        alerts.flush(settings, http=http)
    assert http.take() == [("live", ""), ("live", "")]


def test_keepalive_pings_quiet_event_checks_but_never_a_failing_one(alerting):
    settings, http = alerting
    alerts.fail("signin", "ended")
    alerts.flush(settings, http=http)
    http.take()
    alerts.flush(settings, keepalive=True, http=http)
    assert sorted(path for path, _ in http.take()) == ["capture", "soma", "web"]


def test_without_ping_urls_nothing_is_sent_and_notes_do_not_pile_up(settings):
    http = Pings()
    alerts.ok("live")
    alerts.flush(settings, http=http)
    assert http.seen == [] and alerts._noted == {}


def test_a_ping_that_fails_never_breaks_the_job(alerting):
    settings, http = alerting
    http.post = lambda *a, **kw: (_ for _ in ()).throw(httpx.ConnectError("down"))
    alerts.ok("live")
    alerts.flush(settings, http=http)


def page(*likes, total=None):
    return {
        "total": len(likes) if total is None else total,
        "items": [
            {"added_at": at, "track": {"id": tid, "external_ids": {"isrc": isrc}}}
            for tid, at, isrc in likes
        ],
    }


class Routes:
    """A web client whose two routes return the given pages, in order."""

    def __init__(self, web, official):
        self.web_pages, self.official_pages = list(web), list(official)

    def _liked(self, offset, limit):
        return self.web_pages.pop(0)

    def _get(self, url, params):
        result = self.official_pages.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


A = ("a", "2026-12-25T10:00:00Z", "USAAA0000001")
B = ("b", "2026-12-24T10:00:00Z", "USAAA0000002")


def test_routes_that_agree_compare_clean():
    assert alerts.compare_routes(Routes([page(A, B)], [page(A, B)]), "US") is None


def test_a_like_landing_between_the_two_reads_is_not_a_mismatch():
    client = Routes([page(B), page(A, B)], [page(A, B), page(A, B)])
    assert alerts.compare_routes(client, "US") is None


def test_a_repeated_difference_names_the_fields_and_no_values():
    wrong = ("a", "2026-12-25T10:00:00Z", "USZZZ9999999")
    client = Routes([page(wrong, B)] * 2, [page(A, B, total=3)] * 2)
    assert alerts.compare_routes(client, "US") == "fields that differ: total, isrc"


@pytest.fixture
def web_open(monkeypatch):
    monkeypatch.setattr(quota, "web_open", lambda settings, now: True)


def test_the_daily_look_runs_once_a_day_and_reports_a_mismatch(alerting, web_open):
    settings, http = alerting
    alerts.daily(settings, Routes([page(A)] * 2, [page(B)] * 2), NOW, http=http)
    alerts.flush(settings, http=http)
    sent = dict(http.take())
    assert sent["compare/fail"].endswith("Detail: fields that differ: track id, added_at, isrc")
    alerts.daily(settings, Routes([], []), NOW, http=http)  # same day: no second read
    assert alerts._noted == {}


def test_an_official_limit_is_no_verdict_and_the_look_runs_again(alerting, web_open):
    settings, http = alerting
    limited = httpx.HTTPStatusError("429", request=None, response=None)
    alerts.daily(settings, Routes([page(A)], [limited]), NOW, http=http)
    assert "compare" not in alerts._noted
    alerts.daily(settings, Routes([page(A)], [page(A)]), NOW, http=http)
    assert alerts._noted["compare"] is None


def test_a_closed_web_route_is_not_compared(alerting, monkeypatch):
    settings, http = alerting
    monkeypatch.setattr(quota, "web_open", lambda settings, now: False)
    alerts.daily(settings, Routes([], []), NOW, http=http)
    assert "compare" not in alerts._noted


def test_a_new_spogo_release_is_reported_once_a_week(alerting, web_open):
    settings, http = alerting
    client = object()  # the official client alone: nothing to compare
    alerts.daily(settings, client, NOW, http=http)
    assert alerts._noted == {"spogo": None}, "the first release seen is the baseline"
    alerts._noted.clear()
    http.release = {"tag_name": "v2", "html_url": "https://github.test/v2"}
    alerts.daily(settings, client, NOW.replace(day=30), http=http)
    assert alerts._noted == {}, "not looked at again within a week"
    alerts.daily(settings, client, NOW.replace(year=2027, month=1, day=2), http=http)
    assert alerts._noted == {"spogo": "v2 (was v1): https://github.test/v2"}


def test_every_check_explains_itself_and_has_a_schedule():
    for check in alerts.CHECKS.values():
        assert check.name.startswith("Music Sync: ") and "Fix" in check.fix
        assert check.timeout >= 60 and check.grace >= 60 and check.after >= 1
