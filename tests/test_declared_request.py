"""Declared POST requests (ADR 0021): the catalog schema, the core that sends them, the reader and provenance.

Every fixture is synthetic and written here by hand (hard rule 5); nothing reaches a publisher. The HTTP-level
behaviour of a POST (headers, body bytes, redirects) is tested against a local server in test_fetch.py.
"""

from __future__ import annotations

import dataclasses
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
from health_data_registry.registry import CatalogEntry, load_registry
from health_data_registry.source_config import (
    MAX_BODIES,
    MAX_BODY_BYTES,
    MAX_PARAM_VALUES,
    HttpsFileConfig,
    PostRequest,
)
from health_data_registry.store import (
    FetchLog,
    RawFetch,
    build_snapshot,
    load_metadata,
    read_fetch_log,
    request_provenance,
    write_ndjson,
)
from tests.adapters.helpers import HOST, entry, fetch_of
from tests.declared_request_helpers import BODY, SEASONS, request

API = f"https://{HOST}/toy/data"
CSV = b"title line\nREGION,WEEK,% ILI\nNation,1,2.5\n"


def post_entry(**overrides: Any) -> CatalogEntry:
    return entry("https_file", {"format": "csv", "header_row": 2, "request": request(**overrides)})


# ------------------------------------------------------------------------------------------- catalog schema


def test_a_declared_body_is_filled_once_with_whole_values_into_fixed_bytes() -> None:
    (payload,) = PostRequest.model_validate(request()).payloads()
    assert json.loads(payload) == {
        **BODY,
        "Seasons": [{"ID": 64, "Name": "64"}, {"ID": 65, "Name": "65"}, {"ID": 66, "Name": "66"}],
    }
    # compact, sorted keys, the same bytes every time, whatever order the catalog writes the keys in
    assert payload.startswith(b'{"AppVersion":"Public","RegionTypeId":3,"Regions":[{"ID":0,"Name":""}],')
    reordered = {k: BODY[k] for k in reversed(list(BODY))}
    assert PostRequest.model_validate(request(bodies=[reordered])).payloads() == (payload,)


@pytest.mark.parametrize(("each", "first"), [("number", 7), ("text", "7")])
def test_a_parameter_fills_plain_numbers_or_text(each: str, first: Any) -> None:
    req = request(params=[{"at": "/Seasons", "first": 7, "last": 8, "each": each}])
    (payload,) = PostRequest.model_validate(req).payloads()
    assert json.loads(payload)["Seasons"][0] == first


def test_every_body_gets_the_same_list_and_parameters_never_add_a_body() -> None:
    req = PostRequest.model_validate(request(bodies=[BODY, {**BODY, "RegionTypeId": 5}]))
    payloads = req.payloads()
    assert len(payloads) == 2
    assert json.loads(payloads[0])["Seasons"] == json.loads(payloads[1])["Seasons"]


def test_a_form_body_is_url_encoded_text_in_sorted_order() -> None:
    req = PostRequest.model_validate(
        {"method": "POST", "encoding": "form", "bodies": [{"b": "x y", "a": "1"}]}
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
        ({"params": [], "bodies": [{"a": i} for i in range(MAX_BODIES + 1)]}, "at most"),
        ({"params": [], "bodies": [{}]}, "empty"),
        ({"bodies": [BODY, BODY]}, "same"),
        ({"params": [], "bodies": [{"a": "x" * 600}]}, "at most 512"),
        ({"params": [], "bodies": [{"k" * 600: 1}]}, "not a body key"),
        ({"params": [], "bodies": [{"a": 1.5}]}, "whole numbers"),
        ({"params": [], "bodies": [{"a": [[[[[[[[[1]]]]]]]]]}]}, "deeper"),
        ({"params": [], "bodies": [{f"k{i}": "x" * 500 for i in range(40)}]}, f"{MAX_BODY_BYTES:,}"),
        ({"params": [], "bodies": [{"api_key": "x"}]}, "credential"),
        ({"params": [], "bodies": [{"Authorization": "x"}]}, "credential"),
        ({"params": [], "bodies": [{"a": {"b": [{"Password": "x"}]}}]}, "credential"),  # at any depth
        ({"params": [], "bodies": [{"X-Amz-Signature": "x"}]}, "credential"),
        ({"bodies": [{**BODY, "Seasons": [1]}]}, "must declare as \\[\\]"),
        ({"bodies": [{k: v for k, v in BODY.items() if k != "Seasons"}]}, "must declare as \\[\\]"),
        ({"params": [{**SEASONS, "at": "Seasons"}]}, "pattern"),
        ({"params": [{**SEASONS, "at": "/a/b"}]}, "pattern"),
        ({"params": [{**SEASONS, "first": 5, "last": 4}]}, "before it starts"),
        ({"params": [{**SEASONS, "first": -1}]}, "greater than or equal"),
        ({"params": [{**SEASONS, "last": 100_001}]}, "less than or equal"),
        ({"params": [{**SEASONS, "first": 0, "last": MAX_PARAM_VALUES}]}, f"at most {MAX_PARAM_VALUES}"),
        ({"params": [{**SEASONS, "each": "date"}]}, "number"),
        ({"params": [{**SEASONS, "each": {}}]}, "1 to 8 keys"),
        ({"params": [{**SEASONS, "each": {f"k{i}": "number" for i in range(9)}}]}, "1 to 8 keys"),
        ({"params": [{**SEASONS, "each": {"api_key": "text"}}]}, "credential"),  # a parameter's keys too
        ({"params": [{**SEASONS, "each": {"Token": "number"}}]}, "credential"),
        ({"params": [{**SEASONS, "each": {"x" * 600: "number"}}]}, "not a body key"),
        ({"params": [{**SEASONS, "each": {"": "number"}}]}, "not a body key"),
        ({"params": [SEASONS, SEASONS]}, "different key"),
        ({"params": [{**SEASONS, "at": f"/k{i}"} for i in range(5)]}, "at most 4"),
        ({"params": [{**SEASONS, "step": 2}]}, "Extra inputs"),
        ({"headers": {"Cookie": "a"}}, "Extra inputs"),
        ({"url": "https://elsewhere.example.gov/"}, "Extra inputs"),
    ],
)
def test_a_request_out_of_bounds_is_refused_at_catalog_load(overrides: dict[str, Any], match: str) -> None:
    with pytest.raises(ValidationError, match=match):
        PostRequest.model_validate(request(**overrides))


def test_the_schema_and_the_fetcher_share_one_body_ceiling() -> None:
    assert MAX_BODY_BYTES == fetch_mod.MAX_POST_BODY


def test_a_pinned_sha256_is_refused_with_more_than_one_body() -> None:
    pin = "a" * 64
    two = request(bodies=[BODY, {**BODY, "RegionTypeId": 5}])
    with pytest.raises(ValidationError, match="expected_sha256 pins one file"):
        HttpsFileConfig.model_validate({"format": "csv", "expected_sha256": pin, "request": two})
    one = HttpsFileConfig.model_validate({"format": "csv", "expected_sha256": pin, "request": request()})
    assert one.expected_sha256 == pin


def test_a_form_body_maps_text_to_text_only() -> None:
    with pytest.raises(ValidationError, match="text to text"):
        PostRequest.model_validate({"method": "POST", "encoding": "form", "bodies": [{"a": 1}]})


def test_a_get_source_config_is_written_out_as_before_and_a_post_one_carries_its_request() -> None:
    assert "request" not in HttpsFileConfig(format="csv").model_dump(mode="json")
    assert "request" in HttpsFileConfig.model_validate({"format": "csv", "request": request()}).model_dump()
    assert adapters.method_digest(post_entry()) != adapters.method_digest(
        post_entry(params=[{**SEASONS, "last": 65}])
    )  # a changed season range is a new snapshot


def test_no_get_catalog_entry_writes_out_a_request() -> None:
    # Every GET source keeps its method digest, so its snapshot id (ADR 0021 section 4); only the sources that
    # declare a request write one out.
    reg = load_registry(Path(__file__).resolve().parents[1])
    posts = set()
    for ds in reg:
        dumped = ds.entry.source.config().model_dump(mode="json")
        dumped = dumped.get("atlasplus", dumped)  # dashboard_export keeps its request in the flavour's block
        if getattr(ds.entry.source.config(), "request", None) is None:
            assert "request" not in dumped, ds.id
        else:
            assert "request" in dumped, ds.id
            posts.add(ds.id)
    assert posts == {"cdc_fluview_ilinet", "cdc_atlasplus_sti", "cdc_atlasplus_tb", "cdc_atlasplus_hepatitis"}


def test_a_request_is_refused_on_browser_and_live_sources_and_on_other_types() -> None:
    with pytest.raises(ValidationError, match="never sent through the browser"):
        entry("https_file", {"format": "csv", "request": request()}, browser=True)
    doc = post_entry().model_dump(mode="json", exclude_none=True)
    doc["licence"]["redistribution"] = False
    with pytest.raises(ValidationError, match="read live"):
        CatalogEntry.model_validate(doc)
    with pytest.raises(ValidationError, match="Extra inputs"):
        entry("socrata", {"request": request()})
    takers = {name for name, t in adapters.TYPES.items() if t.takes_request}
    assert takers == {"https_file", "dashboard_export"}  # ADR 0023 gives the capability to a second type
    assert all(
        "request" not in t.config_model.model_fields for t in adapters.TYPES.values() if not t.takes_request
    )


@given(first=st.integers(0, 10_000), count=st.integers(1, MAX_PARAM_VALUES))
def test_a_range_fills_exactly_its_values(first: int, count: int) -> None:
    req = request(params=[{**SEASONS, "first": first, "last": first + count - 1}])
    (payload,) = PostRequest.model_validate(req).payloads()
    seasons = json.loads(payload)["Seasons"]
    assert [s["ID"] for s in seasons] == list(range(first, first + count))
    assert all(s["Name"] == str(s["ID"]) for s in seasons)


_TEXT = st.text(st.characters(blacklist_categories=("Cs",)), max_size=40)
_KEY = _TEXT.filter(lambda k: bool(k) and not __import__("health_data_registry.access").access._secret(k))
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


def getter(tmp_path: Path, *entries: Any, robots: Any = False) -> crawl.PoliteGetter:
    reg = FakeRegistry(list(entries))
    return crawl.fetcher(reg, FetchLog(tmp_path, "toy_source"), sleep=lambda s: None, robots=robots)


def declared(get: crawl.PoliteGetter, e: CatalogEntry) -> list[RawFetch]:
    send = get.declared_for(e.source)
    assert send is not None
    return list(send(API))


def test_declared_sends_every_body_in_order_to_the_api_url_and_nothing_else(
    tmp_path: Path, sent: Recorder
) -> None:
    e = post_entry(bodies=[BODY, {**BODY, "RegionTypeId": 5}])
    got = declared(getter(tmp_path, e), e)
    payloads = e.source.config().request.payloads()
    assert [c["body"] for c in sent.calls] == list(payloads)
    for call in sent.calls:
        assert call["url"] == API and call["method"] == "POST" and call["max_redirects"] == 0
        assert call["content_type"] == "application/json; charset=utf-8"
        assert call["allowed_hosts"] == frozenset({HOST})
        assert set(call["headers"]) == {"Accept"}  # nothing a catalog entry could add
    shas = [hashlib.sha256(p).hexdigest() for p in payloads]
    assert [(g.method, g.request_index, g.request_sha256, g.url) for g in got] == [
        ("POST", 0, shas[0], API),
        ("POST", 1, shas[1], API),
    ]
    rows = read_fetch_log(tmp_path, "toy_source")
    assert [(r["method"], r["request_index"], r["request_sha256"]) for r in rows] == [
        ("POST", 0, shas[0]),
        ("POST", 1, shas[1]),
    ]


def test_a_source_without_a_request_sends_none(tmp_path: Path, sent: Recorder) -> None:
    e = entry("https_file", {"format": "csv"})
    with pytest.raises(fetch_mod.FetchRefused, match="declares a request"):
        declared(getter(tmp_path, e), e)
    assert sent.calls == []


def test_a_plain_get_of_a_post_source_api_url_is_refused(tmp_path: Path, sent: Recorder) -> None:
    e = post_entry()
    get = getter(tmp_path, e)
    for call in (
        lambda: get(API),
        lambda: get.for_source(e.source)(API),
        lambda: get(API + "#x"),
        lambda: get.for_source(e.source)(API + "?x=1"),  # the same endpoint with a query asks it too
    ):
        with pytest.raises(fetch_mod.FetchRefused) as caught:
            call()
        assert caught.value.code == "undeclared_request"
    assert sent.calls == []


def test_a_url_under_the_api_url_never_carries_a_body(tmp_path: Path, sent: Recorder) -> None:
    e = post_entry()
    getter(tmp_path, e).for_source(e.source)(API + "/other")
    (call,) = sent.calls
    assert "body" not in call and "method" not in call


def test_a_get_source_is_fetched_and_logged_exactly_as_before(tmp_path: Path, sent: Recorder) -> None:
    e = entry("https_file", {"format": "csv"})
    got = getter(tmp_path, e).for_source(e.source)(API)
    (call,) = sent.calls
    assert set(call) == {"url", "allowed_hosts", "headers", "timeout"}  # the call a GET always made
    assert got.method == "GET" and got.request_sha256 is None and got.request_index is None
    (row,) = read_fetch_log(tmp_path, "toy_source")
    assert not {"method", "request_index", "request_sha256"} & set(row)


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
    declared(getter(tmp_path, e), e)
    assert len(calls) == 2 and calls[0] == calls[1] == e.source.config().request.payloads()[0]


@pytest.mark.parametrize(
    "refusal",
    [
        fetch_mod.FetchRefused(
            "redirect_refused", "The publisher redirected it.", status=307, location="https://x/"
        ),
        fetch_mod.FetchRefused("http_error", "The publisher answered with status 400.", status=400),
    ],
)
def test_a_refused_post_names_the_next_step_and_is_not_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refusal: fetch_mod.FetchRefused
) -> None:
    calls: list[str] = []

    def refuse(url: str, **kw: Any) -> fetch_mod.FetchResult:
        calls.append(url)
        raise refusal

    monkeypatch.setattr(fetch_mod, "fetch", refuse)
    e = post_entry()
    with pytest.raises(fetch_mod.FetchRefused) as caught:
        declared(getter(tmp_path, e), e)
    assert caught.value.code == refusal.code and caught.value.status == refusal.status and calls == [API]
    assert caught.value.message.endswith(crawl.POST_NEXT_STEP)
    assert "last snapshot" in caught.value.message and "maintainer" in caught.value.message


@pytest.mark.parametrize(
    "refusal",
    [
        fetch_mod.FetchRefused("timeout", "The publisher took too long to answer."),
        fetch_mod.FetchRefused("http_error", "The publisher answered with status 500.", status=500),
        fetch_mod.FetchRefused("tls_error", "The secure connection failed."),
    ],
)
def test_a_transient_refusal_of_a_post_keeps_its_own_next_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refusal: fetch_mod.FetchRefused
) -> None:
    def refuse(url: str, **kw: Any) -> fetch_mod.FetchResult:
        raise refusal

    monkeypatch.setattr(fetch_mod, "fetch", refuse)
    monkeypatch.setattr(crawl, "RETRIES", 1)
    e = post_entry()
    with pytest.raises(fetch_mod.FetchRefused) as caught:
        declared(getter(tmp_path, e), e)
    assert caught.value.code == refusal.code and crawl.POST_NEXT_STEP not in caught.value.message


def test_every_log_row_of_a_post_names_its_request_failures_included(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ok = Recorder()
    tries: list[int] = []

    def flaky(url: str, **kw: Any) -> fetch_mod.FetchResult:
        tries.append(1)
        if len(tries) == 1:
            raise fetch_mod.FetchRefused("http_error", "busy", status=503)
        return ok(url, **kw)

    monkeypatch.setattr(fetch_mod, "fetch", flaky)
    e = post_entry()
    declared(getter(tmp_path, e), e)
    sha = hashlib.sha256(e.source.config().request.payloads()[0]).hexdigest()
    rows = read_fetch_log(tmp_path, "toy_source")
    assert [r["status"] for r in rows] == ["error", "ok"]
    assert all((r["method"], r["request_index"], r["request_sha256"]) == ("POST", 0, sha) for r in rows)


def _disallowing_policy() -> crawl.Robots:
    from urllib.robotparser import RobotFileParser

    policy = crawl.Robots(frozenset({HOST}), government_hosts=frozenset({HOST}), sleep=lambda s: None)
    rules = RobotFileParser()
    rules.parse(["User-agent: *", "Disallow: /"])
    policy.rules[HOST] = rules
    return policy


def test_robots_binds_a_post_even_on_a_government_host(tmp_path: Path, sent: Recorder) -> None:
    e = post_entry()
    with pytest.raises(fetch_mod.FetchRefused) as caught:
        declared(getter(tmp_path, e, robots=_disallowing_policy()), e)
    assert caught.value.code == "robots_disallowed" and sent.calls == []
    assert caught.value.message.endswith(crawl.POST_NEXT_STEP)


def _refused_robots_policy(monkeypatch: pytest.MonkeyPatch) -> crawl.Robots:
    policy = crawl.Robots(frozenset({HOST}), government_hosts=frozenset({HOST}), sleep=lambda s: None)
    monkeypatch.setattr(policy, "_fetch_robots", lambda host: (403, b"", None))
    return policy


def test_a_post_never_takes_the_override_for_a_refused_robots_txt(
    tmp_path: Path, sent: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = post_entry()
    with pytest.raises(fetch_mod.FetchRefused) as caught:
        declared(getter(tmp_path, e, robots=_refused_robots_policy(monkeypatch)), e)
    assert caught.value.code == "robots_disallowed" and "403" in caught.value.message and sent.calls == []
    # A GET on the same government host still reads under the override, as before.
    g = entry("https_file", {"format": "csv"})
    getter(tmp_path, g, robots=_refused_robots_policy(monkeypatch)).for_source(g.source)(API)
    assert len(sent.calls) == 1


def test_a_get_on_a_government_host_still_takes_the_override(tmp_path: Path, sent: Recorder) -> None:
    e = entry("https_file", {"format": "csv"})
    get = getter(tmp_path, e, robots=_disallowing_policy())
    get.for_source(e.source)(API)
    assert get.overridden == [API] and len(sent.calls) == 1


# ------------------------------------------------------------------------------------------- the reader


class BoundFake:
    """A getter that can be bound to one source and send its declared bodies, as crawl.fetcher's can."""

    def __init__(self, answers: list[bytes]) -> None:
        self.answers = answers
        self.declared_calls = 0
        self.posted: list[str] = []
        self.gets: list[str] = []

    def __call__(self, url: str) -> RawFetch:
        self.gets.append(url)
        return fetch_of(url, CSV)

    def for_source(self, source: Any) -> Any:
        return self

    def declared_for(self, source: Any) -> Any:
        def send(url: str) -> Iterator[RawFetch]:
            self.declared_calls += 1
            for i, body in enumerate(source.config().request.payloads()):
                self.posted.append(url)
                raw = fetch_of(url, self.answers[i])
                yield RawFetch(url=raw.url, content=raw.content, sha256=raw.sha256,
                               retrieved_at=raw.retrieved_at, method="POST", request_index=i,
                               request_sha256=hashlib.sha256(body).hexdigest())  # fmt: skip

        return send


def test_the_reader_reads_each_declared_answer_in_order() -> None:
    e = post_entry(bodies=[BODY, {**BODY, "RegionTypeId": 5}])
    site = BoundFake([CSV, b"title\nREGION,WEEK,% ILI\nState A,1,X\n"])
    pages = list(adapters.pages(e, site))
    assert site.declared_calls == 1 and site.gets == []
    assert [r["REGION"] for p in pages for r in p.records] == ["Nation", "State A"]
    assert [r["% ILI"] for p in pages for r in p.records] == ["2.5", "X"]  # as sent, never changed
    assert [p.fetch.request_index for p in pages] == [0, 1]


OTHER = b"title\nREGION,WEEK,% ILI\nState A,1,X\n"
TWO = [BODY, {**BODY, "RegionTypeId": 5}]


def test_the_reader_keeps_max_rows_across_answers_and_sends_no_more_than_it_reads() -> None:
    e = post_entry(bodies=TWO)
    site = BoundFake([CSV, OTHER])
    pages = list(adapters.pages(e, site, max_rows=1))
    assert sum(len(p.records) for p in pages) == 1
    assert site.posted == [API]  # the second body was never sent


def test_publisher_fields_reads_every_declared_answer() -> None:
    site = BoundFake([CSV, OTHER])
    fields = adapters.publisher_fields(post_entry(bodies=TWO), site)
    assert {"REGION", "WEEK", "% ILI"} <= fields and site.posted == [API, API]


def test_answers_with_different_headers_are_refused() -> None:
    e = post_entry(bodies=TWO)
    lacks = b"title\nREGION,WEEK\nState A,1\n"
    for read in (lambda s: list(adapters.pages(e, s)), lambda s: adapters.publisher_fields(e, s)):
        with pytest.raises(adapters.LayoutError, match="request body 2 has the header"):
            read(BoundFake([CSV, lacks]))


def test_two_identical_answers_with_rows_are_refused() -> None:
    with pytest.raises(adapters.LayoutError, match="byte for byte the answer to request body 1"):
        list(adapters.pages(post_entry(bodies=TWO), BoundFake([CSV, CSV])))
    empty = b"title\nREGION,WEEK,% ILI\n"  # no rows: nothing would load twice
    pages = list(adapters.pages(post_entry(bodies=TWO), BoundFake([empty, empty])))
    assert [len(p.records) for p in pages] == [0, 0]


def test_max_rows_bounds_every_declared_answer_together() -> None:
    e = entry("https_file", {"format": "csv", "header_row": 2, "max_rows": 1, "request": request(bodies=TWO)})
    with pytest.raises(adapters.LayoutError, match="more than 1 rows in all"):
        list(adapters.pages(e, BoundFake([CSV, OTHER])))


def test_the_declared_request_goes_to_the_address_the_scope_check_passed() -> None:
    site = BoundFake([CSV])
    scoped = adapters.scoped(post_entry(), site)
    checked = Scoped(entry=scoped.entry, check=lambda url: url + "#checked", inner=scoped.inner,
                     declarer=scoped.declarer)  # fmt: skip
    list(checked.declared())
    assert site.posted == [API + "#checked"]


def test_an_unbound_getter_cannot_send_a_declared_request() -> None:
    def plain(url: str) -> RawFetch:
        raise AssertionError("a plain getter is never asked")

    with pytest.raises(NoDeclaredRequest, match="nothing was sent"):
        list(adapters.pages(post_entry(), plain))
    scoped = adapters.scoped(post_entry(), plain)
    assert isinstance(scoped, Scoped) and scoped.declarer is None


def test_a_get_source_reads_through_the_scoped_getter_as_before() -> None:
    site = BoundFake([])
    pages = list(adapters.pages(entry("https_file", {"format": "csv", "header_row": 2}), site))
    assert site.gets == [API] and site.declared_calls == 0 and pages[0].fetch.method == "GET"


# ------------------------------------------------------------------------------------------- provenance


def _raw(method: str = "GET", body: bytes | None = None, index: int | None = None) -> RawFetch:
    raw = fetch_of(API, CSV)
    sha = hashlib.sha256(body).hexdigest() if body else None
    return RawFetch(url=raw.url, content=raw.content, sha256=raw.sha256, retrieved_at=raw.retrieved_at,
                    method=method, request_sha256=sha, request_index=index)  # fmt: skip


def test_a_refresh_keeps_each_request_when_it_drops_the_bytes() -> None:
    kept = crawl.without_bytes(_raw("POST", b"{1}", 2))
    assert kept.content == b"" and (kept.method, kept.request_index) == ("POST", 2)
    assert kept.request_sha256 == hashlib.sha256(b"{1}").hexdigest()
    assert request_provenance([kept])[0]["request_index"] == 2


def test_the_manifest_names_each_request_only_for_a_post_source() -> None:
    assert request_provenance([_raw(), _raw()]) == []
    a, b = _raw("POST", b"{1}", 0), _raw("POST", b"{2}", 1)
    assert request_provenance([a, b]) == [
        {
            "url": API,
            "method": "POST",
            "request_index": 0,
            "request_sha256": a.request_sha256,
            "sha256": a.sha256,
        },
        {
            "url": API,
            "method": "POST",
            "request_index": 1,
            "request_sha256": b.request_sha256,
            "sha256": b.sha256,
        },
    ]


def test_provenance_rows_name_the_method_and_body_hash_only_for_a_post_source() -> None:
    row = ["toy_source", API, "2026-12-11", "a" * 64, "s", "1.0.0"]
    rows = [row, [*row[:3], "b" * 64, *row[4:]]]
    assert tools.with_requests({"type": "https_file"}, rows) == (rows, False)
    reqs = [
        {"method": "POST", "request_sha256": "c" * 64, "sha256": "a" * 64},
        {"method": "POST", "request_sha256": "d" * 64, "sha256": "b" * 64},
    ]
    out, unpaired = tools.with_requests({"type": "https_file", "requests": reqs}, rows)
    assert [r[-2:] for r in out] == [["POST", "c" * 64], ["POST", "d" * 64]] and not unpaired
    # Requests that can't be matched to the files, by count or by response sha256, are never paired, and said so.
    assert tools.with_requests({"requests": reqs[:1]}, rows) == (rows, True)
    assert tools.with_requests({"requests": reqs[::-1]}, rows) == (rows, True)
    assert "couldn't be matched" in tools.REQUESTS_UNPAIRED


def test_the_raw_load_metadata_names_each_request_only_for_a_post_source() -> None:
    ds: Any = SimpleNamespace(
        id="toy_source", contract=SimpleNamespace(raw_load=SimpleNamespace(mode="full"), version="1")
    )
    (get,) = load_metadata(ds, "s", [_raw()])["fetches"]
    assert not {"method", "request_index", "request_sha256"} & set(get)
    post = _raw("POST", b"{1}", 0)
    (one,) = load_metadata(ds, "s", [post])["fetches"]
    assert (one["method"], one["request_index"], one["request_sha256"]) == ("POST", 0, post.request_sha256)


def _post_dataset(tmp_path: Path, bodies: list[dict[str, Any]]) -> Any:
    """The synthetic toy dataset, read with a declared POST of ``bodies`` instead of its own GET."""
    from tests.conftest import write_registry

    ds = load_registry(write_registry(tmp_path / f"reg-{len(bodies)}-{bodies[0]['a']}")).get("toy_cases")
    doc = ds.entry.model_dump(mode="json", exclude_none=True)
    src = doc["source"]
    doc["source"] = {
        "type": "https_file",
        **{k: src[k] for k in ("host", "dataset", "landing_url", "api_url")},
        "https_file": {"format": "csv", "request": {"method": "POST", "encoding": "json", "bodies": bodies}},
    }
    return dataclasses.replace(ds, entry=CatalogEntry.model_validate(doc))


def _answers(ds: Any) -> list[RawFetch]:
    from tests.conftest import RECORDS, raw_fetch

    got = raw_fetch(ds.entry.source.api_url, RECORDS)
    return [
        dataclasses.replace(got, method="POST", request_index=i, request_sha256=hashlib.sha256(b).hexdigest())
        for i, b in enumerate(ds.entry.source.config().request.payloads())
    ]


def test_a_post_snapshot_names_each_request_in_order_and_its_bodies_are_part_of_its_id(
    tmp_path: Path,
) -> None:
    from tests.conftest import RECORDS

    page = tmp_path / "p.ndjson"
    write_ndjson(page, RECORDS)
    lake = tmp_path / "lake"
    lake.mkdir()
    ds = _post_dataset(tmp_path, [{"a": 1}, {"a": 2}])
    fetches = _answers(ds)
    m = build_snapshot(lake, ds, fetches, [page])
    assert [(r["request_index"], r["request_sha256"]) for r in m.method["requests"]] == [
        (f.request_index, f.request_sha256) for f in fetches
    ]
    meta = json.loads((lake / "raw_records" / "toy_cases" / f"{m.snapshot_id}.meta.json").read_text())
    assert [(f["method"], f["request_index"]) for f in meta["fetches"]] == [("POST", 0), ("POST", 1)]
    # The same answer bytes to different declared bodies is a different snapshot.
    other = _post_dataset(tmp_path, [{"a": 3}, {"a": 4}])
    again = build_snapshot(lake, other, _answers(other), [page])
    assert [f.sha256 for f in _answers(other)] == [f.sha256 for f in fetches]
    assert again.snapshot_id != m.snapshot_id


NO_ROWS = b"title\nREGION,WEEK,% ILI\n"


def test_an_answer_with_no_rows_is_named_in_the_provenance() -> None:
    """#674: an empty answer to one declared body used to leave no trace beside the other bodies' rows."""
    first, second = adapters.pages(post_entry(bodies=TWO), BoundFake([CSV, NO_ROWS]))
    assert first.provenance == {}
    assert second.provenance == {"empty_answer_body_2": hashlib.sha256(NO_ROWS).hexdigest()}
    both = adapters.pages(post_entry(bodies=TWO), BoundFake([NO_ROWS, NO_ROWS]))
    assert [sorted(p.provenance) for p in both] == [["empty_answer_body_1"], ["empty_answer_body_2"]]


def test_a_get_source_with_no_rows_records_nothing_new() -> None:
    get_source = entry("https_file", {"format": "csv", "header_row": 2})
    (page,) = adapters.pages(get_source, lambda url: fetch_of(url, NO_ROWS))
    assert page.records == [] and page.provenance == {}
