"""Declared POST requests (ADR 0021): the catalog schema, the core that sends them, the reader and provenance.

Every fixture is synthetic and written here by hand (hard rule 5); nothing reaches a publisher. The HTTP-level
behaviour of a POST (headers, body bytes, redirects) is tested against a local server in test_fetch.py.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from health_data_registry import adapters, crawl, tools
from health_data_registry import fetch as fetch_mod
from health_data_registry.adapters import NoDeclaredRequest, Scoped
from health_data_registry.source_config import (
    MAX_BODIES,
    MAX_BODY_BYTES,
    MAX_PARAM_VALUES,
    HttpsFileConfig,
    PostRequest,
)
from health_data_registry.store import FetchLog, RawFetch, read_fetch_log, request_provenance
from tests.adapters.helpers import HOST, entry, fetch_of

API = f"https://{HOST}/toy/data"
CSV = b"title line\nREGION,WEEK,% ILI\nNation,1,2.5\n"

# A body shaped like a public download endpoint's: fixed values, one list expanded from a declared range.
BODY: dict[str, Any] = {
    "AppVersion": "Public",
    "Source": [{"ID": 1, "Name": "Toy"}],
    "RegionTypeId": 3,
    "Regions": [{"ID": 0, "Name": ""}],
    "Seasons": {"$each": "season", "$item": {"ID": "{season}", "Name": "{season!s}"}},
}


def request(**overrides: Any) -> dict[str, Any]:
    return {"method": "POST", "encoding": "json", "params": {"season": {"first": 64, "last": 66}},
            "bodies": [BODY], **overrides}  # fmt: skip


def post_entry(**overrides: Any) -> Any:
    return entry("https_file", {"format": "csv", "header_row": 2, "request": request(**overrides)})


# ------------------------------------------------------------------------------------------- catalog schema


def test_a_declared_body_expands_once_into_fixed_bytes() -> None:
    (payload,) = PostRequest.model_validate(request()).payloads()
    assert json.loads(payload) == {
        "AppVersion": "Public",
        "Source": [{"ID": 1, "Name": "Toy"}],
        "RegionTypeId": 3,
        "Regions": [{"ID": 0, "Name": ""}],
        "Seasons": [{"ID": 64, "Name": "64"}, {"ID": 65, "Name": "65"}, {"ID": 66, "Name": "66"}],
    }
    # compact, in declared key order, the same bytes every time
    assert payload.startswith(b'{"AppVersion":"Public","Source":[{"ID":1,')
    assert PostRequest.model_validate(request()).payloads() == (payload,)


def test_a_form_body_is_url_encoded_text() -> None:
    req = PostRequest.model_validate(
        {"method": "POST", "encoding": "form", "bodies": [{"a": "1", "b": "x y"}]}
    )
    assert req.payloads() == (b"a=1&b=x+y",) and req.content_type == "application/x-www-form-urlencoded"


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        ({"method": "PUT"}, "method"),
        ({"method": "GET"}, "method"),
        ({"method": "post"}, "method"),
        ({"encoding": "xml"}, "encoding"),
        ({"bodies": []}, "at least 1"),
        ({"bodies": [{"a": i} for i in range(MAX_BODIES + 1)]}, "at most"),
        ({"bodies": [{}]}, "empty"),
        ({"bodies": [BODY, BODY]}, "same"),
        ({"bodies": [{"a": "x" * 600}]}, "at most 512"),
        ({"bodies": [{"k" * 600: 1}]}, "at most 512"),
        ({"bodies": [{"a": "line\nbreak"}]}, "line break"),
        ({"bodies": [{"a": 1.5}]}, "whole numbers"),
        ({"bodies": [{"a": [[[[[[[[[1]]]]]]]]]}]}, "deeper"),
        ({"bodies": [{f"k{i}": "x" * 500 for i in range(40)}]}, f"{MAX_BODY_BYTES:,}"),
        ({"bodies": [{"$a": 1}]}, "not a body key"),
        ({"bodies": [{"a": "{season}"}]}, "names no parameter"),
        ({"bodies": [{"a": "{nope}"}]}, "names no parameter"),
        ({"bodies": [{"a": "x{season}"}]}, "not a placeholder"),
        ({"bodies": [{"a": "{{season}}"}]}, "not a placeholder"),
        ({"bodies": [{"a": {"$each": "nope", "$item": 1}}]}, "not a declared parameter"),
        ({"bodies": [{"a": {"$each": "season"}}]}, "exactly two keys"),
        ({"bodies": [{"a": {"$each": "season", "$item": 1, "b": 2}}]}, "exactly two keys"),
        ({"bodies": [{"a": {"$each": "season", "$item": {"$each": "season", "$item": 1}}}]}, "already"),
        ({"bodies": [{"api_key": "x"}]}, "credential"),
        ({"bodies": [{"Authorization": "x"}]}, "credential"),
        ({"bodies": [{"sessionId": "x"}]}, "credential"),
        ({"bodies": [{"Password": "x"}]}, "credential"),
        ({"params": {"season": {"first": 5, "last": 4}}}, "before it starts"),
        ({"params": {"season": {"first": -1, "last": 4}}}, "greater than or equal"),
        ({"params": {"season": {"first": 0, "last": MAX_PARAM_VALUES}}}, f"at most {MAX_PARAM_VALUES}"),
        ({"params": {"Season": {"first": 0, "last": 1}}}, "lower-case"),
        ({"params": {"season": {"first": 0, "last": 1, "step": 2}}}, "Extra inputs"),
        ({"headers": {"Cookie": "a"}}, "Extra inputs"),
        ({"url": "https://elsewhere.example.gov/"}, "Extra inputs"),
    ],
)
def test_a_request_out_of_bounds_is_refused_at_catalog_load(overrides: dict[str, Any], match: str) -> None:
    with pytest.raises(ValidationError, match=match):
        PostRequest.model_validate(request(**overrides))


def test_a_form_body_maps_text_to_text_only() -> None:
    with pytest.raises(ValidationError, match="text to text"):
        PostRequest.model_validate({"method": "POST", "encoding": "form", "bodies": [{"a": 1}]})


def test_a_get_source_digest_is_unchanged_and_a_post_digest_follows_the_bytes() -> None:
    get = HttpsFileConfig(format="csv").model_dump(mode="json")
    assert "request" not in get and "request_sha256" not in get
    one = HttpsFileConfig.model_validate({"format": "csv", "request": request()}).model_dump(mode="json")
    (payload,) = PostRequest.model_validate(request()).payloads()
    assert one["request_sha256"] == [hashlib.sha256(payload).hexdigest()]
    # key order is part of what is sent, so it is part of the digest even though the digest sorts keys
    reordered = {k: BODY[k] for k in reversed(list(BODY))}
    two = HttpsFileConfig.model_validate({"format": "csv", "request": request(bodies=[reordered])})
    assert two.model_dump(mode="json")["request_sha256"] != one["request_sha256"]
    assert adapters.method_digest(post_entry()) != adapters.method_digest(post_entry(bodies=[reordered]))


def test_a_request_is_refused_on_a_browser_source_and_on_other_types() -> None:
    with pytest.raises(ValidationError, match="never sent through the browser"):
        entry("https_file", {"format": "csv", "request": request()}, browser=True)
    with pytest.raises(ValidationError, match="Extra inputs"):
        entry("socrata", {"request": request()})
    takers = {name for name, t in adapters.TYPES.items() if t.takes_request}
    assert takers == {"https_file"}
    assert all(
        "request" not in t.config_model.model_fields for t in adapters.TYPES.values() if not t.takes_request
    )


@given(first=st.integers(0, 10_000), count=st.integers(1, MAX_PARAM_VALUES))
def test_a_range_expands_to_exactly_its_values(first: int, count: int) -> None:
    req = request(params={"season": {"first": first, "last": first + count - 1}})
    (payload,) = PostRequest.model_validate(req).payloads()
    seasons = json.loads(payload)["Seasons"]
    assert [s["ID"] for s in seasons] == list(range(first, first + count))
    assert all(s["Name"] == str(s["ID"]) for s in seasons)


_TEXT = st.text(st.characters(blacklist_characters="{}\r\n\x00", blacklist_categories=("Cs",)), max_size=40)
_KEY = _TEXT.filter(lambda k: k and not k.startswith("$") and not __import__("re").search(
    r"(?i)(pass|secret|token|api[_-]?key|auth|cookie|session|credential)", k))  # fmt: skip
_JSON = st.recursive(
    st.none() | st.booleans() | st.integers(-(10**9), 10**9) | _TEXT,
    lambda inner: st.lists(inner, max_size=4) | st.dictionaries(_KEY, inner, max_size=4),
    max_leaves=20,
)


@given(body=st.dictionaries(_KEY, _JSON, min_size=1, max_size=6))
def test_any_plain_body_within_bounds_is_sent_as_declared(body: dict[str, Any]) -> None:
    try:
        req = PostRequest.model_validate({"method": "POST", "encoding": "json", "bodies": [body]})
    except ValidationError:
        return  # over a bound (size or depth): refused at load, never sent
    (payload,) = req.payloads()
    assert json.loads(payload) == body and len(payload) <= MAX_BODY_BYTES


# ------------------------------------------------------------------------------------------- the core


@dataclass
class FakeRegistry:
    """What crawl.fetcher reads from a registry: its hosts, and each dataset's catalog entry."""

    entries: list[Any]
    hosts: frozenset[str] = frozenset({HOST})

    def __iter__(self) -> Iterator[Any]:
        return iter(SimpleNamespace(entry=e) for e in self.entries)


@dataclass
class Recorder:
    """Stands in for fetch.fetch: records each call and answers 200 with ``body``."""

    body: bytes = CSV
    calls: list[dict[str, Any]] = field(default_factory=list)

    def __call__(self, url: str, **kw: Any) -> fetch_mod.FetchResult:
        self.calls.append({"url": url, **kw})
        sent = kw.get("body")
        return fetch_mod.FetchResult(
            url=url, final_url=url, status=200, content=self.body, content_type="application/octet-stream",
            sha256=hashlib.sha256(self.body).hexdigest(), retrieved_at=datetime(2026, 12, 11, tzinfo=UTC),
            method=kw.get("method", "GET"), request_sha256=hashlib.sha256(sent).hexdigest() if sent else None,
        )  # fmt: skip


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> Recorder:
    rec = Recorder()
    monkeypatch.setattr(fetch_mod, "fetch", rec)
    return rec


def getter(tmp_path: Path, *entries: Any) -> crawl.PoliteGetter:
    reg = FakeRegistry(list(entries))
    return crawl.fetcher(reg, FetchLog(tmp_path, "toy_source"), sleep=lambda s: None, robots=False)


def test_the_core_sends_only_the_declared_bytes_to_the_api_url(tmp_path: Path, sent: Recorder) -> None:
    e = post_entry()
    send = getter(tmp_path, e).for_request(e.source)
    assert send is not None
    got = send(0)
    (payload,) = e.source.config().request.payloads()
    (call,) = sent.calls
    assert call["url"] == API and call["method"] == "POST" and call["body"] == payload
    assert call["content_type"] == "application/json; charset=utf-8" and call["max_redirects"] == 0
    assert call["allowed_hosts"] == frozenset({HOST})
    assert set(call["headers"]) == {"Accept"}  # nothing a catalog entry could add
    sha = hashlib.sha256(payload).hexdigest()
    assert got.method == "POST" and got.request_sha256 == sha and got.url == API
    (row,) = read_fetch_log(tmp_path, "toy_source")
    assert row["status"] == "ok" and row["method"] == "POST" and row["request_sha256"] == sha


@pytest.mark.parametrize("index", [1, -1, 99, True])
def test_an_undeclared_body_is_refused_before_anything_is_sent(
    tmp_path: Path, sent: Recorder, index: int
) -> None:
    e = post_entry()
    send = getter(tmp_path, e).for_request(e.source)
    assert send is not None
    with pytest.raises(fetch_mod.FetchRefused) as caught:
        send(index)
    assert caught.value.code == "undeclared_request" and sent.calls == []


def test_a_source_without_a_request_sends_none(tmp_path: Path, sent: Recorder) -> None:
    e = entry("https_file", {"format": "csv"})
    send = getter(tmp_path, e).for_request(e.source)
    assert send is not None
    with pytest.raises(fetch_mod.FetchRefused, match="declares a request"):
        send(0)
    assert sent.calls == []


def test_a_plain_get_of_a_post_source_is_refused(tmp_path: Path, sent: Recorder) -> None:
    e = post_entry()
    get = getter(tmp_path, e)
    for call in (lambda: get(API), lambda: get.for_source(e.source)(API)):
        with pytest.raises(fetch_mod.FetchRefused) as caught:
            call()
        assert caught.value.code == "undeclared_request"
    assert sent.calls == []


def test_a_get_source_is_fetched_and_logged_exactly_as_before(tmp_path: Path, sent: Recorder) -> None:
    e = entry("https_file", {"format": "csv"})
    got = getter(tmp_path, e).for_source(e.source)(API)
    (call,) = sent.calls
    assert set(call) == {"url", "allowed_hosts", "headers", "timeout"}  # the call a GET always made
    assert got.method == "GET" and got.request_sha256 is None
    (row,) = read_fetch_log(tmp_path, "toy_source")
    assert "method" not in row and "request_sha256" not in row


def test_a_post_is_retried_with_the_same_bytes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[bytes] = []
    ok = Recorder()

    def flaky(url: str, **kw: Any) -> fetch_mod.FetchResult:
        calls.append(kw["body"])
        if len(calls) == 1:
            raise fetch_mod.FetchRefused("http_error", "busy", status=503)
        return ok(url, **kw)

    monkeypatch.setattr(fetch_mod, "fetch", flaky)
    e = post_entry()
    send = getter(tmp_path, e).for_request(e.source)
    assert send is not None
    send(0)
    assert len(calls) == 2 and calls[0] == calls[1] == e.source.config().request.payloads()[0]


def test_a_redirect_refused_by_the_fetcher_is_not_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def redirect(url: str, **kw: Any) -> fetch_mod.FetchResult:
        calls.append(url)
        raise fetch_mod.FetchRefused("redirect_refused", "moved", status=307, location="https://x.example/")

    monkeypatch.setattr(fetch_mod, "fetch", redirect)
    e = post_entry()
    send = getter(tmp_path, e).for_request(e.source)
    assert send is not None
    with pytest.raises(fetch_mod.FetchRefused) as caught:
        send(0)
    assert caught.value.code == "redirect_refused" and calls == [API]


# ------------------------------------------------------------------------------------------- the reader


class BoundFake:
    """A getter that can be bound to one source and send its declared bodies, as crawl.fetcher's can."""

    def __init__(self, answers: list[bytes]) -> None:
        self.answers = answers
        self.sent: list[int] = []
        self.gets: list[str] = []

    def __call__(self, url: str) -> RawFetch:
        self.gets.append(url)
        return fetch_of(url, CSV)

    def for_source(self, source: Any) -> Any:
        return self

    def for_request(self, source: Any) -> Any:
        def send(index: int) -> RawFetch:
            self.sent.append(index)
            body = source.config().request.payloads()[index]
            raw = fetch_of(source.api_url, self.answers[index])
            return RawFetch(url=raw.url, content=raw.content, sha256=raw.sha256, retrieved_at=raw.retrieved_at,
                            method="POST", request_sha256=hashlib.sha256(body).hexdigest())  # fmt: skip

        return send


def test_the_reader_sends_each_declared_body_in_order_and_reads_each_answer() -> None:
    second = {**BODY, "RegionTypeId": 5}
    e = post_entry(bodies=[BODY, second])
    site = BoundFake([CSV, b"title\nREGION,WEEK,% ILI\nState A,1,X\n"])
    pages = list(adapters.pages(e, site))
    assert site.sent == [0, 1] and site.gets == []
    assert [r["REGION"] for p in pages for r in p.records] == ["Nation", "State A"]
    assert [r["% ILI"] for p in pages for r in p.records] == ["2.5", "X"]  # as sent, never changed
    assert all(p.fetch.method == "POST" and p.fetch.request_sha256 for p in pages)
    assert pages[0].fetch.request_sha256 != pages[1].fetch.request_sha256


def test_the_reader_stops_sending_once_max_rows_are_read() -> None:
    e = post_entry(bodies=[BODY, {**BODY, "RegionTypeId": 5}])
    site = BoundFake([CSV, CSV])
    pages = list(adapters.pages(e, site, max_rows=1))
    assert site.sent == [0] and sum(len(p.records) for p in pages) == 1


def test_publisher_fields_reads_the_first_declared_answer() -> None:
    site = BoundFake([CSV])
    fields = adapters.publisher_fields(post_entry(), site)
    assert {"REGION", "WEEK", "% ILI"} <= fields and site.sent == [0]


def test_an_unbound_getter_cannot_send_a_declared_request() -> None:
    def plain(url: str) -> RawFetch:
        raise AssertionError("a plain getter is never asked")

    with pytest.raises(NoDeclaredRequest, match="nothing was sent"):
        list(adapters.pages(post_entry(), plain))
    scoped = adapters.scoped(post_entry(), plain)
    assert isinstance(scoped, Scoped) and scoped.sender is None


def test_a_get_source_reads_through_the_scoped_getter_as_before() -> None:
    site = BoundFake([])
    pages = list(adapters.pages(entry("https_file", {"format": "csv", "header_row": 2}), site))
    assert site.gets == [API] and site.sent == [] and pages[0].fetch.method == "GET"


# ------------------------------------------------------------------------------------------- provenance


def _raw(method: str = "GET", body: bytes | None = None) -> RawFetch:
    raw = fetch_of(API, CSV)
    sha = hashlib.sha256(body).hexdigest() if body else None
    return RawFetch(url=raw.url, content=raw.content, sha256=raw.sha256, retrieved_at=raw.retrieved_at,
                    method=method, request_sha256=sha)  # fmt: skip


def test_the_manifest_names_each_request_only_for_a_post_source() -> None:
    assert request_provenance([_raw(), _raw()]) == []
    a, b = _raw("POST", b"{1}"), _raw("POST", b"{2}")
    assert request_provenance([a, b]) == [
        {"url": API, "method": "POST", "request_sha256": a.request_sha256, "sha256": a.sha256},
        {"url": API, "method": "POST", "request_sha256": b.request_sha256, "sha256": b.sha256},
    ]


def test_provenance_rows_name_the_method_and_body_hash_only_for_a_post_source() -> None:
    row = ["toy_source", API, "2026-12-11", "a" * 64, "s", "1.0.0"]
    rows = [row, [*row[:3], "b" * 64, *row[4:]]]
    assert tools.with_requests({"type": "https_file"}, rows) == rows
    reqs = [{"method": "POST", "request_sha256": "c" * 64}, {"method": "POST", "request_sha256": "d" * 64}]
    out = tools.with_requests({"type": "https_file", "requests": reqs}, rows)
    assert [r[-2:] for r in out] == [["POST", "c" * 64], ["POST", "d" * 64]]
    assert tools.with_requests({"requests": reqs[:1]}, rows) == rows  # a mismatched list is never paired
