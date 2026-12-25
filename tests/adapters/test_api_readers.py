# SPDX-License-Identifier: Apache-2.0
"""The Socrata, OData and CSV readers through ``adapters.pages``: what each asks for, hands on and refuses."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from health_data_registry import adapters
from health_data_registry.adapters import LayoutError, Page, https_csv, socrata, tableau
from health_data_registry.registry import CatalogEntry
from health_data_registry.store import RawFetch
from tests.adapters.helpers import HOST, Site, entry, fetch_of

API = f"https://{HOST}/toy/data"


def _json(value: object) -> bytes:
    return json.dumps(value).encode()


def _records(pages: list[Page]) -> list[dict[str, Any]]:
    return [r for page in pages for r in page.records]


# ---------------------------------------------------------------------------
# Socrata
# ---------------------------------------------------------------------------


class Table:
    """Answers each Socrata page from ``rows`` by its $limit and $offset, recording the queries."""

    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows
        self.queries: list[dict[str, str]] = []

    def __call__(self, url: str) -> RawFetch:
        query = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
        self.queries.append(query)
        start = int(query["$offset"])
        return fetch_of(url, _json(self.rows[start : start + int(query["$limit"])]))


def _socrata(**block: Any) -> CatalogEntry:
    return entry("socrata", {"page_size": 2, **block})


ROWS = [{"a": str(i)} for i in range(5)]


@pytest.mark.parametrize(
    ("max_rows", "asked"),
    [
        (None, [("2", "0"), ("2", "2"), ("2", "4")]),
        (3, [("2", "0"), ("1", "2")]),
        (4, [("2", "0"), ("2", "2")]),
        (0, []),
    ],
)
def test_socrata_pagesInRowOrderUpToTheRowsAsked(max_rows: int | None, asked: list[tuple[str, str]]) -> None:
    table = Table(ROWS)
    got = list(adapters.pages(_socrata(), table, max_rows=max_rows, fields=["b", "a"]))
    assert [(q["$limit"], q["$offset"]) for q in table.queries] == asked
    assert _records(got) == ROWS[:max_rows]
    assert all(q["$order"] == ":id" and q["$select"] == "`a`,`b`" for q in table.queries)
    assert not any("$where" in q for q in table.queries)


def test_socrata_pageUrl_replacesDeclaredPagingAndKeepsTheRest() -> None:
    declared = f"{API}?$limit=9&$offset=9&$order=x&$select=y&kind=a"
    query = parse_qs(urlsplit(socrata.page_url(declared, limit=2, offset=4)).query)
    assert query == {"kind": ["a"], "$order": [":id"], "$limit": ["2"], "$offset": ["4"]}


def test_socrata_selectAll_namesNoColumns() -> None:
    table = Table(ROWS[:1])
    list(adapters.pages(_socrata(select="all"), table, fields=["a"]))
    assert "$select" not in table.queries[0]


def test_socrata_pageLimit_allowsExactlyThatManyPages() -> None:
    assert _records(list(adapters.pages(_socrata(max_pages=3), Table(ROWS)))) == ROWS
    table = Table(ROWS)
    with pytest.raises(socrata.SocrataPageLimitError):
        list(adapters.pages(_socrata(max_pages=2), table))
    assert len(table.queries) == 2


def test_socrata_rows_nestedValuesAsSortedJsonText_othersSetAside() -> None:
    nested = {"point": {"lon": 2, "lat": 1}, "tags": ["x"], "n": None, "s": "7"}
    (page,) = adapters.pages(entry("socrata"), Table([nested, "stray"]))
    assert page.records == [{"point": '{"lat": 1, "lon": 2}', "tags": '["x"]', "n": None, "s": "7"}]
    assert [r["sha256"] for r in page.rejected] == [hashlib.sha256(b'"stray"').hexdigest()]
    assert page.fetch.sha256 == hashlib.sha256(_json([nested, "stray"])).hexdigest()


@pytest.mark.parametrize(
    ("declared", "where"),
    [
        ("", "date >= '2022-01-01' AND date < '2025-01-01' AND state in ('al','ny')"),
        (
            "?kind=a&$where=n>1",
            "(n>1) AND date >= '2022-01-01' AND date < '2025-01-01' AND state in ('al','ny')",
        ),
    ],
)
def test_socrata_scopedRead_asksOnlyForThoseStatesAndYears(declared: str, where: str) -> None:
    ask_by = {"place_field": "state", "place_values": "postal_lower", "date_field": "date"}
    source = entry(
        "socrata", {"ask_by": ask_by}, api_url=f"https://{HOST}/resource/toy0-data.json" + declared
    )
    table = Table(ROWS)
    scope = {"state": frozenset({"ny", "al"}), "date": frozenset({"2024", "2022"})}
    list(adapters.pages(source, table, scope=scope))
    assert table.queries[0]["$where"] == where
    assert table.queries[0].get("kind") == ("a" if declared else None)


@pytest.mark.parametrize("values", [set(), {"NY"}, {"ny", "n'y"}, {"20244"}])
def test_socrata_scope_takesStateCodesAndYearsOnly(values: set[str]) -> None:
    with pytest.raises(ValueError):
        socrata.scope_where({"state": frozenset(values)}, "date")


def _fields(meta: object) -> set[str]:
    url = f"https://{HOST}/api/views/toy.json"
    return adapters.publisher_fields(entry("socrata"), Site({url: _json(meta)}))


def test_socrata_publisherFields_skipTheSystemColumns() -> None:
    columns = [{"fieldName": ":id"}, {"fieldName": "state"}, {"fieldName": "year"}]
    assert _fields({"columns": columns}) == {"state", "year"}
    assert _fields({}) == set()


@pytest.mark.parametrize(
    "meta", [[], {"columns": {}}, {"columns": ["fieldName"]}, {"columns": [{"name": "state"}]}]
)
def test_socrata_publisherFields_otherShapesRefused(meta: object) -> None:
    with pytest.raises(LayoutError):
        _fields(meta)


# ---------------------------------------------------------------------------
# OData
# ---------------------------------------------------------------------------


def _feed(*pages: list[Any]) -> Site:
    urls = [API, *(f"{API}?$skiptoken={i}" for i in range(1, len(pages)))]
    answers = {}
    for i, values in enumerate(pages):
        more = {"@odata.nextLink": urls[i + 1]} if i + 1 < len(pages) else {}
        answers[urls[i]] = _json({"value": values, **more})
    return Site(answers)


FEED = ([{"a": "1", "deep": {}, "list": []}, "stray"], [{"a": "2"}, {"a": "3"}], [{"a": "4"}])


@pytest.mark.parametrize(
    ("max_rows", "rows", "requests"), [(None, 4, 3), (0, 0, 1), (2, 2, 2), (3, 3, 2), (4, 4, 3)]
)
def test_odata_followsNextLinksUpToTheRowsAsked(max_rows: int | None, rows: int, requests: int) -> None:
    feed = _feed(*FEED)
    got = list(adapters.pages(entry("odata"), feed, max_rows=max_rows))
    assert _records(got) == [{"a": str(i)} for i in range(1, rows + 1)]
    assert len(feed.calls) == requests
    assert [page.fetch.url for page in got] == feed.calls
    assert [r["sha256"] for r in got[0].rejected] == [hashlib.sha256(b'"stray"').hexdigest()]


def test_odata_exactlyTheAllowedPages_areAllRead() -> None:
    feed = _feed([{"Id": 1}], [{"Id": 2}])
    assert _records(list(adapters.pages(entry("odata", {"max_pages": 2}), feed))) == [{"Id": 1}, {"Id": 2}]


def test_odata_morePagesThanAllowed_refused() -> None:
    feed = _feed(*FEED)
    with pytest.raises(LayoutError):
        list(adapters.pages(entry("odata", {"max_pages": 2}), feed))
    assert len(feed.calls) == 2


@pytest.mark.parametrize(("declared", "top"), [("", "?$top=1"), ("?f=1", "?f=1&$top=1")])
def test_odata_publisherFields_readFromOneRow(declared: str, top: str) -> None:
    source = entry("odata", api_url=API + declared)
    assert adapters.publisher_fields(source, Site({API + top: _json({"value": [{"b": 1, "a": 2}, {"c": 1}]})})) == {
        "a",
        "b",
    }  # fmt: skip
    assert adapters.publisher_fields(source, Site({API + top: _json({"value": []})})) == set()
    with pytest.raises(LayoutError):  # not a feed: never read as a source with no fields
        adapters.publisher_fields(source, Site({API + top: _json({})}))


# ---------------------------------------------------------------------------
# One CSV file
# ---------------------------------------------------------------------------


# A quoted line break, a letter outside ASCII, and one line (the third) without a value per column.
CSV = 'a,b\r\n1,"x\r\ny"\r\n2,3,4\r\n3,\xf1\r\n4,d\r\n5,e\r\n'.encode("latin-1")
READ = [{"a": "1", "b": "x\r\ny"}, {"a": "3", "b": "\xf1"}, {"a": "4", "b": "d"}, {"a": "5", "b": "e"}]


def _csv_pages(tmp_path: Path, on_disk: bool, **kwargs: Any) -> list[Page]:
    def get(url: str) -> RawFetch:
        raw = fetch_of(url, CSV)
        if not on_disk:
            return raw
        (tmp_path / "file.csv").write_bytes(CSV)
        return replace(raw, content=b"", path=tmp_path / "file.csv")

    return list(adapters.pages(entry("https_csv", encoding="latin-1"), get, **kwargs))


@pytest.mark.parametrize(("on_disk", "sizes"), [(False, [4]), (True, [1, 2, 1])])
def test_csv_valuesAsSent_inChunksOnlyWhenLeftOnDisk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, on_disk: bool, sizes: list[int]
) -> None:
    monkeypatch.setattr(https_csv, "CHUNK_ROWS", 2)  # two lines a chunk, the unreadable one counted
    got = _csv_pages(tmp_path, on_disk)
    assert [len(page.records) for page in got] == sizes
    assert _records(got) == READ
    set_aside = [r["sha256"] for page in got for r in page.rejected]
    assert set_aside == [hashlib.sha256(_json(["2", "3", "4"])).hexdigest()]


@pytest.mark.parametrize(("max_rows", "sizes"), [(0, [0]), (1, [1]), (2, [1, 1]), (3, [1, 2])])
def test_csv_maxRows_stopsAtExactlyThatMany(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, max_rows: int, sizes: list[int]
) -> None:
    monkeypatch.setattr(https_csv, "CHUNK_ROWS", 2)
    got = _csv_pages(tmp_path, True, max_rows=max_rows)
    assert [len(page.records) for page in got] == sizes
    assert _records(got) == READ[:max_rows]


def test_csv_records_keepALineBreakInsideAValueAsSent() -> None:
    assert https_csv.records(entry("https_csv"), b'a\r\n"x\r\ny"\r\n') == [{"a": "x\r\ny"}]


# ---------------------------------------------------------------------------
# The registered types
# ---------------------------------------------------------------------------


def test_tableauType_handsTheReadsLimitsToItsReader(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[object, ...]] = []

    def read(source: CatalogEntry, get: object, *, max_rows: int, fields: list[str]) -> list[Page]:
        seen.append((source, get, max_rows, fields))
        return []

    monkeypatch.setattr(tableau, "pages", read)
    source = entry("socrata")  # the stand-in reader takes whatever entry it is given
    config: Any = None
    asked = adapters.Read(entry=source, config=config, get=Site({}), max_rows=3, fields=["a"])
    reader = adapters.TYPES["tableau"].pages
    assert reader is not None
    assert list(reader(asked)) == []
    assert seen == [(source, asked.get, 3, ["a"])]
