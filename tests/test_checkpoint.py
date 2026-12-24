"""checkpoint.py: what counts as the same request, the same crawl and a spent run. Fakes only."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import checkpoint
from health_data_registry.crawl import override_notes
from health_data_registry.fetch import FetchRefused
from health_data_registry.store import RawFetch
from tests.ingest_helpers import crawl, response


class Echo:
    """A getter whose answer depends on every argument it is sent, and that counts the requests."""

    def __init__(self) -> None:
        self.asked = 0

    def __call__(self, url: str, *args: Any, **kwargs: Any) -> RawFetch:
        self.asked += 1
        return response(f"{url} {args} {sorted(kwargs.items())}")


def test_requests_that_differ_in_an_argument_never_share_a_saved_response(tmp_path: Path) -> None:
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = [
        ((), {}),
        ((1,), {}),
        ((2,), {}),
        ((), {"page": 1}),
        ((), {"page": 2}),
    ]
    first, again = Echo(), Echo()
    get = crawl(tmp_path).wrap(first)
    got = [get("u", *args, **kwargs).content for args, kwargs in calls]
    assert got == [Echo()("u", *args, **kwargs).content for args, kwargs in calls]
    resumed = crawl(tmp_path).wrap(again)
    assert [resumed("u", *args, **kwargs).content for args, kwargs in calls] == got
    assert (first.asked, again.asked) == (len(calls), 0)


def test_another_scope_or_other_declarations_are_another_crawl(tmp_path: Path) -> None:
    crawl(tmp_path, scope="2024").wrap(response)("u")
    assert crawl(tmp_path, scope="2025").saved("u") is None
    assert crawl(tmp_path, scope="2024").saved("u") is not None
    assert checkpoint.fingerprint({"page_size": 1}) != checkpoint.fingerprint({"page_size": 2})


def refuse(url: str) -> RawFetch:
    raise FetchRefused("rate_limited", "Run it again later.")


def saved_then_refused(tmp_path: Path) -> checkpoint.Crawl:
    """A crawl with one response saved, at "saved", and one request refused, at "u"."""
    c = crawl(tmp_path)
    c.wrap(response)("saved")
    with pytest.raises(FetchRefused):
        c.wrap(refuse)("u")
    return c


def test_an_error_stays_until_its_request_succeeds_or_the_config_changes(tmp_path: Path) -> None:
    saved_then_refused(tmp_path)
    assert list(crawl(tmp_path).errors.values()) == ["u: Run it again later."]
    changed = crawl(tmp_path, config="b")
    assert changed.errors == {} and changed.saved("saved") is not None  # the responses are still used
    resumed = crawl(tmp_path)
    resumed.wrap(response)("u")
    assert resumed.errors == {} and crawl(tmp_path).errors == {}


def test_a_finished_crawl_forgets_its_responses_and_errors(tmp_path: Path) -> None:
    c = saved_then_refused(tmp_path)
    c.complete()
    held = json.loads(c.path.read_text(encoding="utf-8"))
    assert (held["complete"], held["units"], held["errors"]) == (True, {}, {})


def test_the_time_limit_counts_from_the_start_of_the_run(tmp_path: Path) -> None:
    now = [100.0]
    get = crawl(tmp_path, time_limit_s=10, clock=lambda: now[0]).wrap(response)
    now[0] = 109.0
    get("u1")
    now[0] = 110.0
    with pytest.raises(checkpoint.TimeUp):
        get("u2")


class Binding:
    """A getter that binds to a source, and says what it overrode (crawl.PoliteGetter does both)."""

    overridden = ["https://data.example.gov/x"]
    robots_overrides: list[str] = []

    def __init__(self) -> None:
        self.asked: list[str] = []

    def __call__(self, url: str) -> RawFetch:
        return response(f"unbound {url}")

    def for_source(self, source: str) -> Any:
        def bound(url: str) -> RawFetch:
            self.asked.append(url)
            return response(f"{source} {url}")

        return bound


def test_a_getter_bound_to_a_source_saves_its_place_too(tmp_path: Path) -> None:
    c = crawl(tmp_path)
    bound = c.wrap(Binding()).for_source("one")
    assert bound("u").content == b"one u" and bound.has("u")
    saved = c.saved("u")
    assert saved is not None and saved.content == b"one u"


def test_a_crawl_that_replays_nothing_asks_again_bound_or_not(tmp_path: Path) -> None:
    crawl(tmp_path).wrap(response)("u")  # an earlier response at the same address
    inner = Binding()
    get = crawl(tmp_path).wrap(inner, replay=False)
    bound = get.for_source("one")
    bound("u")
    bound("u")
    assert inner.asked == ["u", "u"] and not get.has("u")


def test_the_wrapped_getter_keeps_what_else_it_says(tmp_path: Path) -> None:
    get = crawl(tmp_path).wrap(Binding())
    assert override_notes(get) == override_notes(Binding())
    plain = crawl(tmp_path).wrap(response)
    assert plain.for_source("one") is plain  # nothing to bind
