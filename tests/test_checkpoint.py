"""checkpoint.py: what counts as the same request, the same crawl and a spent run. Fakes only."""

from __future__ import annotations

import dataclasses
import hashlib
import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from health_data_registry import checkpoint
from health_data_registry.crawl import override_notes
from health_data_registry.fetch import FetchRefused
from health_data_registry.store import RawFetch
from tests.ingest_helpers import Recording, crawl, response


def echo(url: str, *args: Any, **kwargs: Any) -> RawFetch:
    """An answer that depends on every argument sent."""
    return response(f"{url} {args} {sorted(kwargs.items())}")


def test_requests_that_differ_in_an_argument_never_share_a_saved_response(tmp_path: Path) -> None:
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = [
        ((), {}),
        ((1,), {}),
        ((2,), {}),
        ((), {"page": 1}),
        ((), {"page": 2}),
    ]
    first, again = Recording(echo), Recording(echo)
    get = crawl(tmp_path).wrap(first)
    got = [get("u", *args, **kwargs).content for args, kwargs in calls]
    assert got == [echo("u", *args, **kwargs).content for args, kwargs in calls]
    resumed = crawl(tmp_path).wrap(again)
    assert [resumed("u", *args, **kwargs).content for args, kwargs in calls] == got
    assert (len(first.urls), len(again.urls)) == (len(calls), 0)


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
        self.bound = Recording()

    def __call__(self, url: str) -> RawFetch:
        return response(f"unbound {url}")

    def for_source(self, source: str) -> Any:
        self.bound.answer = lambda url: response(f"{source} {url}")
        return self.bound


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
    assert inner.bound.urls == ["u", "u"] and not get.has("u")


def test_the_wrapped_getter_keeps_what_else_it_says(tmp_path: Path) -> None:
    get = crawl(tmp_path).wrap(Binding())
    assert override_notes(get) == override_notes(Binding())
    plain = crawl(tmp_path).wrap(response)
    assert plain.for_source("one") is plain  # nothing to bind


def test_a_fingerprint_ignores_key_order_and_takes_dates() -> None:
    one = {"a": 1, "b": date(2026, 1, 1)}
    other = {"b": date(2026, 1, 1), "a": 1}
    assert checkpoint.fingerprint(one) == checkpoint.fingerprint(other)


def test_a_checkpoint_an_earlier_run_left_on_disk_is_still_read(tmp_path: Path) -> None:
    """The saved layout: a later version that looks elsewhere would ask the publisher for everything again."""
    body = b"u"
    sha = hashlib.sha256(body).hexdigest()
    name = hashlib.sha256(json.dumps("latest").encode()).hexdigest()[:24]
    left = tmp_path / "crawl_state" / "units" / "one" / f"{name}.json"
    left.parent.mkdir(parents=True)
    unit = {"url": "u", "sha256": sha, "retrieved_at": "2026-01-01T00:00:00+00:00"}
    left.write_text(json.dumps({"complete": False, "config": "a", "units": {"u": unit}}), encoding="utf-8")
    c = crawl(tmp_path)
    (tmp_path / "raw" / sha).write_bytes(body)
    assert c.errors == {}
    assert c.saved("u") == response("u")


def test_a_replayed_response_is_the_one_that_was_saved(tmp_path: Path) -> None:
    posted = dataclasses.replace(
        response("u"), method="POST", request_sha256="f" * 64, request_index=1, capture_url="https://c"
    )
    crawl(tmp_path).wrap(lambda _url: posted)("u")
    assert crawl(tmp_path).saved("u") == posted


def test_has_tells_requests_apart_by_their_named_arguments(tmp_path: Path) -> None:
    get = crawl(tmp_path).wrap(echo)
    get("u", page=1)
    assert get.has("u", page=1) and not get.has("u") and not get.has("u", page=2)


@pytest.mark.parametrize(
    ("every_units", "every_s", "step", "flushed_after"),
    [
        (2, 600.0, 1.0, [2, 4]),  # every two new responses, counted afresh after each send
        (100, 10.0, 5.0, [2, 4]),  # or once ten seconds have passed, the tenth second included
    ],
)
def test_what_is_saved_is_sent_when_enough_is_new_or_enough_time_has_passed(
    tmp_path: Path, every_units: int, every_s: float, step: float, flushed_after: list[int]
) -> None:
    now = [1000.0]
    sent: list[int] = []
    c = crawl(tmp_path, every_units=every_units, every_s=every_s, clock=lambda: now[0])
    c.flush = lambda: sent.append(c.asked)
    get = c.wrap(response)
    for i in range(5):
        get(f"u{i}")
        now[0] += step
    assert sent == flushed_after


def test_a_refusal_of_this_client_is_remembered_past_later_failures(tmp_path: Path) -> None:
    c = crawl(tmp_path)
    for url, error in [
        ("busy", FetchRefused("rate_limited", "Run it again later.")),
        ("odd", ValueError("no code on this one")),
        ("refused", FetchRefused("blocked", "Refused.")),
        ("after", ValueError("another")),
    ]:
        with pytest.raises(type(error)):
            c.wrap(Recording(error=error))(url)
        assert c.blocked is (url in ("refused", "after"))
    assert "no code on this one" in c.errors["odd"]  # an error with no message of its own keeps its text


class Declared:
    """A getter that can send a declared request."""

    def __call__(self, url: str) -> RawFetch:
        return response(url)

    def get(self, url: str, source: Any, i: int) -> RawFetch:
        return response(f"{url}#{i}")

    def declared_for(self, source: Any) -> Any:
        return f"whole {source.name}"


def declaring(request: Any) -> Any:
    return SimpleNamespace(name="one", config=lambda: SimpleNamespace(**request))


class NoSend:
    def __call__(self, url: str) -> RawFetch:
        return response(url)

    def declared_for(self, source: Any) -> Any:
        return f"whole {source.name}"


class OnlyGet:
    def __call__(self, url: str) -> RawFetch:
        return response(url)

    def get(self, url: str) -> RawFetch:
        return response(url)


@pytest.mark.parametrize(
    ("get", "request_", "found"),
    [
        (NoSend(), {"request": SimpleNamespace()}, "whole one"),  # nothing to send one body with
        (Declared(), {}, "whole one"),  # no request declared
        (OnlyGet(), {"request": SimpleNamespace()}, None),  # a getter that sends no declared request
    ],
)
def test_a_getter_or_source_that_declares_no_bodies_is_left_as_it_was(
    tmp_path: Path, get: Any, request_: dict[str, Any], found: str | None
) -> None:
    assert crawl(tmp_path).wrap(get).declared_for(declaring(request_)) == found
