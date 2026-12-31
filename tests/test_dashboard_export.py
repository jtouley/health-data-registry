"""dashboard_export, flavour atlasplus (ADR 0023): the catalog schema, the core that sends its declared request, the
reader and provenance. The tests ADR 0023 section 7 asks the fetcher PR for.

Every fixture is synthetic and written here by hand (hard rule 5): the ids, labels and figures are made up; nothing
reaches a publisher. The HTTP-level read timeout is tested against a local server in test_fetch.py.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from health_data_registry import adapters, crawl
from health_data_registry import fetch as fetch_mod
from health_data_registry.adapters import LayoutError, dashboard_export
from health_data_registry.registry import CatalogEntry, Source
from health_data_registry.source_config import (
    MAX_ATLASPLUS_BODIES,
    MAX_ID_TEXT_CHARS,
    MAX_ID_TEXT_IDS,
    AtlasPlusRequest,
    DashboardExportConfig,
    TableauConfig,
)
from health_data_registry.store import FetchLog, RawFetch, read_fetch_log
from tests.adapters.helpers import HOST, entry, fetch_of

API = f"https://{HOST}/toy/data"
BOOK_URL = f"https://{HOST}/api/book/0"
NOTES_URL = f"https://{HOST}/api/notes"
WIDTH = 4  # synthetic rows: indicator, year, suppression, cases


def body(*segments: Any) -> dict[str, Any]:
    return {"VariableIDs": {"id_text": list(segments)}}


def block(bodies: list[dict[str, Any]] | None = None, **over: Any) -> dict[str, Any]:
    return {
        "flavour": "atlasplus",
        "atlasplus": {
            "codebook_url": BOOK_URL,
            "notes_url": NOTES_URL,
            "row_width": WIDTH,
            "request": {"method": "POST", "encoding": "json", "bodies": bodies or [body([1, 2], [10])]},
            **over,
        },
    }


def atlas_entry(bodies: list[dict[str, Any]] | None = None, **source: Any) -> CatalogEntry:
    return entry("dashboard_export", block(bodies), **{"read_timeout_s": 130, **source})


BOOK = json.dumps({"combo": {}, "varvals": [
    {"id": 1, "name": "Toy indicator", "sortid": None, "vtid": 1},
    {"id": 2, "name": "Other indicator", "sortid": None, "vtid": 1},
    {"id": 10, "name": "2024", "sortid": 1, "vtid": 2},
    {"id": 400, "name": "Not Suppressed", "sortid": None, "vtid": 4},
    {"id": 401, "name": "Data suppressed", "sortid": None, "vtid": 4},
]}).encode()  # fmt: skip
ROWS = json.dumps({"sourcedata": [[1, 10, 400, 12.5], [2, 10, 401, None], [1, 10, 999, 3]]}).encode()


# ------------------------------------------------------------------------------------------- catalog schema


def test_id_text_expands_to_the_declared_ids_in_order_as_one_text_value() -> None:
    req = AtlasPlusRequest.model_validate(
        {"method": "POST", "encoding": "json",
         "bodies": [{"VariableIDs": {"id_text": [[206, 207], {"first": 545, "last": 547}, [5023]]}, "Other": "x"}]}
    )  # fmt: skip
    assert req.payloads() == (b'{"Other":"x","VariableIDs":"206,207,545,546,547,5023"}',)


def test_yaml_aliases_give_the_same_bytes_as_the_lists_written_out() -> None:
    with_aliases = yaml.safe_load(
        "bodies:\n"
        "  - VariableIDs: {id_text: [&ind [1, 2], {first: 10, last: 11}, &geo [30]]}\n"
        "  - VariableIDs: {id_text: [*ind, {first: 12, last: 13}, *geo]}\n"
    )["bodies"]
    written = [body([1, 2], {"first": 10, "last": 11}, [30]), body([1, 2], {"first": 12, "last": 13}, [30])]
    make = lambda b: AtlasPlusRequest.model_validate({"method": "POST", "encoding": "json", "bodies": b})  # noqa: E731
    assert make(with_aliases).payloads() == make(written).payloads()
    assert make(written).payloads()[1] == b'{"VariableIDs":"1,2,12,13,30"}'


@pytest.mark.parametrize(
    ("segments", "match"),
    [
        (["206"], "segment is a list"),
        ([["206"]], "whole number"),
        ([[1.5]], "whole number"),
        ([[True]], "whole number"),
        ([[-1]], "from 0 to"),
        ([[100_001]], "from 0 to"),
        ([{"first": 5, "last": 4}], "before it starts"),
        ([{"first": 1}], "first, last"),
        ([[1], [1]], "more than once"),
        ([[1], {"first": 0, "last": 2}], "more than once"),
        ([{"first": 0, "last": MAX_ID_TEXT_IDS}], f"at most {MAX_ID_TEXT_IDS}"),
        ([list(range(MAX_ID_TEXT_IDS)), [99_999]], f"at most {MAX_ID_TEXT_IDS}"),
        ([[[1, 2]]], "whole number"),  # a nested segment
        ([], "one or more segments"),
    ],
)
def test_id_text_is_refused_when_it_holds_anything_but_distinct_ids_within_bounds(
    segments: list[Any], match: str
) -> None:
    with pytest.raises(ValidationError, match=match):
        atlas_entry([body(*segments)])


def test_id_text_is_refused_past_its_character_ceiling(monkeypatch: pytest.MonkeyPatch) -> None:
    """At today's bounds the id ceiling binds first (256 ids of at most 6 digits is 1,791 characters), so the
    character ceiling is exercised with a lower one."""
    from health_data_registry import source_config

    widest = [100_000 - i for i in range(MAX_ID_TEXT_IDS)]
    assert len(source_config._id_text([widest], "x")) <= MAX_ID_TEXT_CHARS
    monkeypatch.setattr(source_config, "MAX_ID_TEXT_CHARS", 100)
    with pytest.raises(ValueError, match="the most is 100"):
        source_config._id_text([widest], "x")


@pytest.mark.parametrize(
    "bad",
    [
        {"VariableIDs": {"id_text": [[1]], "extra": 1}},  # id_text stands alone
        {"Outer": {"Inner": {"id_text": [[1]]}}},  # only at a body's top level
        {"Outer": [{"id_text": [[1]]}]},
        {"api_key": {"id_text": [[1]]}},  # a credential's name is never a body key
    ],
)
def test_id_text_is_a_top_level_value_on_its_own(bad: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        atlas_entry([bad])


def test_id_text_is_refused_on_https_file() -> None:
    with pytest.raises(ValidationError, match="only on a dashboard_export atlasplus request"):
        entry("https_file", {"format": "csv", "request": {"method": "POST", "encoding": "json",
                                                           "bodies": [body([1, 2])]}})  # fmt: skip


def test_one_to_32_bodies_are_accepted_and_33_refused() -> None:
    assert (
        len(atlas_entry([body([i]) for i in range(MAX_ATLASPLUS_BODIES)]).source.config().request.payloads())
        == 32
    )
    with pytest.raises(ValidationError, match="at most 32"):
        atlas_entry([body([i]) for i in range(MAX_ATLASPLUS_BODIES + 1)])
    with pytest.raises(ValidationError, match="at least 1"):
        entry("dashboard_export", {**block(), "atlasplus": {**block()["atlasplus"],
                                                             "request": {"method": "POST", "encoding": "json", "bodies": []}}})  # fmt: skip
    with pytest.raises(ValidationError, match="at most 8"):  # https_file keeps ADR 0021's ceiling
        entry("https_file", {"format": "csv", "request": {"method": "POST", "encoding": "json",
                                                           "bodies": [{"a": i} for i in range(9)]}})  # fmt: skip


def test_a_request_is_taken_only_inside_the_atlasplus_block() -> None:
    with pytest.raises(ValidationError):
        entry("dashboard_export", {**block(), "flavour": "tableau"})
    with pytest.raises(ValidationError, match="Extra inputs"):
        entry("dashboard_export", {**block(), "request": block()["atlasplus"]["request"]})
    with pytest.raises(ValidationError, match="dashboard_export block"):
        entry("dashboard_export")


def test_the_config_exposes_the_nested_request_as_its_own() -> None:
    cfg = atlas_entry().source.config()
    assert isinstance(cfg, DashboardExportConfig)
    assert cfg.request is cfg.atlasplus.request
    assert getattr(TableauConfig(), "request", None) is None


def test_the_codebook_and_notes_must_be_on_the_source_s_own_host() -> None:
    for name in ("codebook_url", "notes_url"):
        with pytest.raises(ValidationError, match=f"atlasplus {name} must be on the source's own host"):
            entry("dashboard_export", block(**{name: "https://elsewhere.example.gov/x"}), read_timeout_s=130)
    with pytest.raises(ValidationError, match="https"):
        entry("dashboard_export", block(codebook_url=f"http://{HOST}/api/book/0"), read_timeout_s=130)


@pytest.mark.parametrize(
    ("url", "match"),
    [
        (f"https://{HOST}/api/book/0?a=1", "no query"),
        (f"https://{HOST}/api/x/../book/0", "written in full"),
        (f"https://{HOST}//api/book/0", "written in full"),
        (f"HTTPS://{HOST}/api/book/0", "https"),  # refused either way, never matched loosely
        (f"https://{HOST}:443/api/book/0", "not a plain https link"),
        (f"https://user@{HOST}/api/book/0", "not a plain https link"),
        (API, "can't be the api_url endpoint"),
    ],
)
def test_the_codebook_and_notes_urls_are_canonical_and_not_the_endpoint(url: str, match: str) -> None:
    """Checked when the catalog loads, so an entry that the scoped getter would refuse at refresh never validates."""
    for name in ("codebook_url", "notes_url"):
        with pytest.raises(ValidationError, match=match):
            entry("dashboard_export", block(**{name: url}), read_timeout_s=130)


def test_a_dashboard_export_source_must_set_its_read_timeout() -> None:
    """Without it every answer (70 to 90 seconds) would time out at the default and be re-sent to CDC."""
    with pytest.raises(ValidationError, match="sets read_timeout_s"):
        entry("dashboard_export", block())


def test_the_declared_ids_are_the_id_text_values_only() -> None:
    req = (
        atlas_entry([{**body([1, 2], {"first": 10, "last": 11}), "Version": "7"}, body([3])])
        .source.config()
        .request
    )
    assert req.declared_ids() == {1, 2, 3, 10, 11}


@pytest.mark.parametrize("text", ["1,2", "206,207,5023"])
def test_a_list_of_ids_written_as_plain_text_is_refused(text: str) -> None:
    with pytest.raises(ValidationError, match=r"declared as \{id_text"):
        atlas_entry([{"VariableIDs": text}])
    assert atlas_entry(
        [{**body([1]), "Version": "7", "Label": "a,b"}]
    )  # one number, or other text, is a value


def test_https_file_refuses_only_the_id_text_shape() -> None:
    """ADR 0023 reserves {id_text: [...]} only; an object with an id_text key among others, or text under it, is
    ordinary JSON for an https_file request."""
    for ok in ({"filter": {"id_text": "abc"}}, {"filter": {"id_text": [1], "and": 2}}):
        entry(
            "https_file", {"format": "csv", "request": {"method": "POST", "encoding": "json", "bodies": [ok]}}
        )
    with pytest.raises(ValidationError, match="only on a dashboard_export atlasplus request"):
        entry("https_file", {"format": "csv", "request": {"method": "POST", "encoding": "json",
                                                           "bodies": [{"filter": {"id_text": [[1]]}}]}})  # fmt: skip


@pytest.mark.parametrize(("value", "match"), [(29.0, "can only lengthen"), (180.0, "can only lengthen"),
                                              (500.0, "can only lengthen")])  # fmt: skip
def test_read_timeout_s_is_bounded_by_the_timeouts_that_already_exist(value: float, match: str) -> None:
    with pytest.raises(ValidationError, match=match):
        atlas_entry(read_timeout_s=value)
    assert atlas_entry(read_timeout_s=fetch_mod.READ_TIMEOUT_S).source.read_timeout_s == 30.0
    assert atlas_entry(read_timeout_s=crawl.FETCH_TIMEOUT_S - 1).source.read_timeout_s == 179.0


def test_read_timeout_s_is_refused_without_a_request_on_a_browser_or_on_a_live_source() -> None:
    with pytest.raises(ValidationError, match="declares none"):
        entry("https_file", {"format": "csv"}, read_timeout_s=130)
    with pytest.raises(ValidationError, match="never sent through the browser"):
        atlas_entry(read_timeout_s=130, browser=True)
    doc = atlas_entry(read_timeout_s=130).model_dump(mode="json", exclude_none=True)
    doc["licence"]["redistribution"] = False  # read live: a live source never declares a request
    with pytest.raises(ValidationError, match="read live"):
        CatalogEntry.model_validate(doc)


def test_the_browser_and_live_tier_guards_see_the_nested_request() -> None:
    with pytest.raises(ValidationError, match="never sent through the browser"):
        atlas_entry(browser=True)
    doc = atlas_entry().model_dump(mode="json", exclude_none=True)
    doc["licence"]["redistribution"] = False
    with pytest.raises(ValidationError, match="read live"):
        CatalogEntry.model_validate(doc)


def test_no_existing_catalog_entry_changes() -> None:
    """Every catalogued source but the AtlasPlus ones writes its config out as before: no dashboard_export block, no
    read timeout."""
    from health_data_registry.registry import load_registry

    atlasplus = set()
    for ds in load_registry():
        dumped = ds.entry.source.model_dump(exclude_none=True)
        if ds.entry.source.kind == "dashboard_export":
            atlasplus.add(ds.id)
            continue
        assert "dashboard_export" not in dumped and "read_timeout_s" not in dumped, ds.id
    assert atlasplus == {"cdc_atlasplus_sti", "cdc_atlasplus_tb", "cdc_atlasplus_hepatitis"}
    assert "dashboard_export" in Source.model_fields


# ------------------------------------------------------------------------------------------- the core


@dataclass
class FakeRegistry:
    entries: list[Any]
    hosts: frozenset[str] = frozenset({HOST})

    def __iter__(self) -> Iterator[Any]:
        return iter(SimpleNamespace(entry=e) for e in self.entries)


@dataclass
class Publisher:
    """Stands in for fetch.fetch: answers each URL from ``answers`` (bytes, or an exception to raise)."""

    answers: dict[str, Any]
    calls: list[dict[str, Any]] = field(default_factory=list)

    def __call__(self, url: str, **kw: Any) -> fetch_mod.FetchResult:
        self.calls.append({"url": url, **kw})
        got = self.answers[url]
        if callable(got) and not isinstance(got, bytes):
            got = got(len(self.calls), kw)
        if isinstance(got, Exception):
            raise got
        sent = kw.get("body")
        return fetch_mod.FetchResult(
            url=url, final_url=url, status=200, content=got, content_type="application/json",
            sha256=hashlib.sha256(got).hexdigest(), retrieved_at=datetime(2026, 12, 12, tzinfo=UTC),
            method=kw.get("method", "GET"), request_sha256=hashlib.sha256(sent).hexdigest() if sent else None,
        )  # fmt: skip


def site(**over: Any) -> Publisher:
    return Publisher({BOOK_URL: BOOK, NOTES_URL: b"<notes/>", API: ROWS, **over})


def getter(tmp_path: Path, e: CatalogEntry) -> crawl.PoliteGetter:
    return crawl.fetcher(
        FakeRegistry([e]), FetchLog(tmp_path, "toy_source"), sleep=lambda s: None, robots=False
    )


def read(
    tmp_path: Path, e: CatalogEntry, pub: Publisher, monkeypatch: pytest.MonkeyPatch
) -> list[adapters.Page]:
    monkeypatch.setattr(fetch_mod, "fetch", pub)
    return list(adapters.pages(e, getter(tmp_path, e)))


def test_a_refresh_reads_the_codebook_the_notes_every_body_and_the_codebook_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = atlas_entry([body([1], [10]), body([2], [10])], read_timeout_s=130)
    pub = site()
    pub.answers[API] = lambda n, kw: ROWS if b'"1,10"' in kw["body"] else json.dumps(
        {"sourcedata": [[2, 10, 400, 7]]}).encode()  # fmt: skip
    pages = read(tmp_path, e, pub, monkeypatch)
    assert [(c["url"], c.get("method", "GET")) for c in pub.calls] == [
        (BOOK_URL, "GET"),
        (NOTES_URL, "GET"),
        (API, "POST"),
        (API, "POST"),
        (BOOK_URL, "GET"),
    ]
    # every fetch of the source uses its own read timeout; the POSTs are never redirected and add no header
    assert all(c["read_timeout"] == 130 for c in pub.calls)
    posts = [c for c in pub.calls if c.get("method") == "POST"]
    assert [c["body"] for c in posts] == list(e.source.config().request.payloads())
    assert all(c["max_redirects"] == 0 and set(c["headers"]) == {"Accept"} for c in posts)
    # provenance: each fetch its own page, the POSTs with their body index and request sha256
    shas = [hashlib.sha256(p).hexdigest() for p in e.source.config().request.payloads()]
    assert [(p.fetch.url, p.fetch.method, p.fetch.request_index, p.fetch.request_sha256) for p in pages] == [
        (BOOK_URL, "GET", None, None), (NOTES_URL, "GET", None, None),
        (API, "POST", 0, shas[0]), (API, "POST", 1, shas[1]), (BOOK_URL, "GET", None, None),
    ]  # fmt: skip
    rows = read_fetch_log(tmp_path, "toy_source")
    assert [r.get("method", "GET") for r in rows] == ["GET", "GET", "POST", "POST", "GET"]


def test_sourcedata_rows_are_kept_as_sent_by_position_suppression_and_unknown_codes_included(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pages = read(tmp_path, atlas_entry(), site(), monkeypatch)
    data = [r for p in pages for r in p.records if r["record_kind"] == "sourcedata"]
    assert [{k: r[k] for k in ("p00", "p01", "p02", "p03")} for r in data] == [
        {"p00": "1", "p01": "10", "p02": "400", "p03": "12.5"},
        {"p00": "2", "p01": "10", "p02": "401", "p03": None},  # a suppressed cell keeps its code, no number
        {
            "p00": "1",
            "p01": "10",
            "p02": "999",
            "p03": "3",
        },  # a code the codebook doesn't list, kept, never guessed
    ]
    assert all(
        r["document_url"] == API and r["document_sha256"] == hashlib.sha256(ROWS).hexdigest() for r in data
    )
    book = [r for p in pages for r in p.records if r["record_kind"] == "codebook"]
    assert {(r["id"], r["name"], r["vtid"]) for r in book} >= {
        ("401", "Data suppressed", "4"),
        ("10", "2024", "2"),
    }
    assert book[0]["sortid"] is None and book[0]["document_url"] == BOOK_URL


def test_a_changed_codebook_builds_no_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pub = site()
    pub.answers[BOOK_URL] = lambda n, kw: BOOK if n == 1 else BOOK.replace(b"Toy indicator", b"Renamed")
    with pytest.raises(LayoutError, match="changed its AtlasPlus codebook while this refresh ran") as caught:
        read(tmp_path, atlas_entry(), pub, monkeypatch)
    assert "keeps its last copy" in str(caught.value) and "run the refresh again" in str(caught.value)
    assert "sha256" not in str(caught.value) and not re.search(r"[0-9a-f]{12}", str(caught.value))  # rule 17
    # both reads, with their hashes, are in the fetch log for a maintainer
    assert [r["url"] for r in read_fetch_log(tmp_path, "toy_source")].count(BOOK_URL) == 2


@pytest.mark.parametrize(
    ("answer", "match"),
    [
        (b"<html>busy</html>", "not the JSON AtlasPlus sends"),
        (b'{"rows": []}', "is not"),
        (b'{"sourcedata": [[1, 10, 400]]}', "holds 3 values, not the 4"),
        (b'{"sourcedata": [[1, 10, 400, {"x": 1}]]}', "nested value"),
        (b'{"sourcedata": [[1, 10, 400, NaN]]}', "not the JSON"),
        (b'{"sourcedata": [[1, 10, 400, 3]], "sourcedata": []}', "not the JSON"),  # a repeated key
    ],
)
def test_an_answer_unlike_atlasplus_s_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: bytes, match: str
) -> None:
    with pytest.raises(LayoutError, match=match):
        read(tmp_path, atlas_entry(), site(**{API: answer}), monkeypatch)


def test_an_empty_answer_is_a_body_with_no_rows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pub = site()
    pub.answers[API] = lambda n, kw: b"{}" if b'"1"' in kw["body"] else ROWS
    pages = read(tmp_path, atlas_entry([body([1]), body([2])]), pub, monkeypatch)
    assert [len(p.records) for p in pages if p.fetch.method == "POST"] == [0, 3]


def test_a_refresh_in_which_every_body_answers_empty_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The codebook's records would otherwise pass the has-rows check on a copy with no data rows."""
    with pytest.raises(LayoutError, match="no data rows for any of the catalog entry's requests"):
        read(tmp_path, atlas_entry([body([1]), body([2])]), site(**{API: b"{}"}), monkeypatch)


def test_a_codebook_with_a_repeated_key_is_refused() -> None:
    with pytest.raises(LayoutError, match="not the JSON"):
        dashboard_export.codebook_records(
            atlas_entry(), fetch_of(BOOK_URL, b'{"varvals": [{"id": 1, "name": "A", "name": "B"}]}')
        )


def test_two_identical_answers_with_rows_are_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(LayoutError, match="byte for byte the answer to request body 1"):
        read(tmp_path, atlas_entry([body([1]), body([2])]), site(), monkeypatch)


def test_a_gateway_timeout_on_a_post_is_not_retried_and_says_what_to_do(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    refusal = fetch_mod.FetchRefused(
        "http_error", "The publisher answered with status 504.", status=504, retry_after=60.0
    )
    pub = site(**{API: refusal})
    with pytest.raises(fetch_mod.FetchRefused) as caught:
        read(tmp_path, atlas_entry(), pub, monkeypatch)
    assert sum(1 for c in pub.calls if c.get("method") == "POST") == 1  # never re-sent
    msg = caught.value.message
    assert (
        caught.value.status == 504
        and "took too long" in msg
        and "last copy, if it has one" in msg
        and "less in each request" in msg
        and caught.value.retry_after == 60.0
    )
    assert "504" not in msg  # plain words, no status code (hard rule 12)


def test_our_own_timeout_on_a_post_is_not_re_sent_and_says_what_a_504_says(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#852: each send starts another long query on CDC's server."""
    pub = site(**{API: fetch_mod.FetchRefused("timeout", "The publisher took too long to answer.")})
    with pytest.raises(fetch_mod.FetchRefused) as caught:
        read(tmp_path, atlas_entry(), pub, monkeypatch)
    assert sum(1 for c in pub.calls if c.get("method") == "POST") == 1
    assert caught.value.code == "timeout" and caught.value.final
    assert caught.value.message == crawl.POST_TOO_SLOW


def test_a_post_that_timed_out_while_connecting_is_sent_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It never reached CDC, so no query is running there."""
    pub = site()
    answer = pub.answers[API]
    posts = []

    def slow_to_connect(n: int, kw: dict[str, Any]) -> Any:
        posts.append(n)
        if len(posts) == 1:
            return fetch_mod.FetchRefused("timeout", "The publisher took too long to answer.", sent=False)
        return answer(n, kw) if callable(answer) else answer

    pub.answers[API] = slow_to_connect
    read(tmp_path, atlas_entry(), pub, monkeypatch)
    assert len(posts) == 2


def test_a_timeout_on_the_codebook_read_is_still_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pub = site()
    pub.answers[BOOK_URL] = lambda n, kw: (
        fetch_mod.FetchRefused("timeout", "The publisher took too long to answer.") if n == 1 else BOOK
    )
    read(tmp_path, atlas_entry(), pub, monkeypatch)
    assert [c["url"] for c in pub.calls].count(BOOK_URL) == 3  # refused once, then read before and after


def test_a_plain_get_of_the_api_url_and_any_other_path_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = atlas_entry()
    pub = site()
    monkeypatch.setattr(fetch_mod, "fetch", pub)
    get = getter(tmp_path, e)
    with pytest.raises(fetch_mod.FetchRefused) as caught:
        get.for_source(e.source)(API)
    assert caught.value.code == "undeclared_request"
    scoped = adapters.scoped(e, get)
    scoped(BOOK_URL)  # the codebook and notes are the type's own exact paths
    scoped(NOTES_URL)
    for other in (
        f"https://{HOST}/api/book/1",
        f"https://{HOST}/api/other",
        "https://elsewhere.example.gov/x",
    ):
        with pytest.raises(Exception, match="outside what the catalog entry"):
            scoped(other)
    assert [c["url"] for c in pub.calls] == [BOOK_URL, NOTES_URL]


def test_the_drift_check_reads_the_codebook_alone_and_reports_ids_it_no_longer_lists() -> None:
    gets: list[str] = []

    def get(url: str) -> RawFetch:
        gets.append(url)
        return fetch_of(url, BOOK)

    fields = adapters.publisher_fields(atlas_entry([body([1, 2], [10])]), get)
    assert gets == [BOOK_URL]  # no data request
    assert {
        "record_kind",
        "p00",
        "p03",
        "id",
        "name",
        "vtid",
        "document_url",
    } <= fields and "p04" not in fields
    with pytest.raises(LayoutError, match=r"no longer lists \(3, 77\)"):
        adapters.publisher_fields(atlas_entry([body([1, 3], [77])]), get)
    # a plain body value is never read as an id: "7" is a version, not a code the codebook must list
    adapters.publisher_fields(atlas_entry([{**body([1, 2], [10]), "Version": "7"}]), get)


def test_a_codebook_without_varvals_is_refused() -> None:
    e = atlas_entry()
    with pytest.raises(LayoutError, match="no varvals"):
        dashboard_export.codebook_records(e, fetch_of(BOOK_URL, b'{"combo": {}}'))
    with pytest.raises(LayoutError, match="named like one this reader adds"):
        dashboard_export.codebook_records(e, fetch_of(BOOK_URL, b'{"varvals": [{"id": 1, "p00": "x"}]}'))
