"""The https_csv adapter and the catalog rules around it, and the Census county load that reads through it, on tiny
hand-written files (no public data)."""

from __future__ import annotations

import csv
import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

import duckdb
import pytest
from pydantic import ValidationError

from health_data_registry.adapters import https_csv, pages, publisher_fields
from health_data_registry.crawl import refresh_dataset
from health_data_registry.registry import CatalogEntry, SemanticModel, Source, load_registry
from health_data_registry.staging import ContractLayoutRefused
from health_data_registry.store import RawFetch, snapshot_dir

URL = "https://www2.census.gov/toy/co-est-toy.csv"
FILE = (
    "SUMLEV,STATE,COUNTY,STNAME,CTYNAME,ESTIMATESBASE2020,POPESTIMATE2020,POPESTIMATE2021,BIRTHS2021\n"
    "040,35,000,New Mexico,New Mexico,100,101,102,7\n"
    "050,35,013,New Mexico,Do\xf1a Ana County,60,61,62,4\n"
    "050,35,001,New Mexico,Bernalillo County,40,40,40,3\n"
).encode("latin-1")


def entry(**source: object) -> CatalogEntry:
    base: dict[str, object] = {
        "portal": "https_csv",
        "host": "www2.census.gov",
        "dataset": "toy",
        "landing_url": "https://www.census.gov/toy.html",
        "api_url": URL,
        "encoding": "latin-1",
    }
    base.update(source)
    return CatalogEntry.model_validate(
        {
            "id": "toy_pop", "title": "t", "agency": "a", "publisher": "p", "level": "federal",
            "research_areas": ["denominator"], "years": {"start": 2020}, "geography": ["state"],
            "shape": "estimate_table", "grain": "g", "refresh": "annual",
            "licence": {"id": "public-domain-us-federal", "redistribution": True, "terms_url": "https://x.gov"},
            "citation": "c", "source": base, "codebook_url": "https://x.gov", "contract": "c", "semantic_model": "s",
            "status": "draft",
        }
    )  # fmt: skip


def fetcher(content: bytes = FILE):  # type: ignore[no-untyped-def]
    calls: list[str] = []

    def get(url: str) -> RawFetch:
        calls.append(url)
        return RawFetch(url, content, hashlib.sha256(content).hexdigest(), datetime(2026, 11, 24, tzinfo=UTC))

    get.calls = calls  # type: ignore[attr-defined]
    return get


def test_records_are_the_file_as_laid_out() -> None:
    get = fetcher()
    got = list(pages(entry(), get))
    assert len(got) == 1 and get.calls == [URL]  # one fetch, no paging
    assert got[0].fetch.content == FILE  # raw bytes kept unchanged
    recs = got[0].records
    assert len(recs) == 3 and recs[1]["CTYNAME"] == "Doña Ana County"
    assert recs[1] == https_csv.records(entry(), FILE)[1]
    assert (recs[1]["ESTIMATESBASE2020"], recs[1]["POPESTIMATE2021"], recs[1]["BIRTHS2021"]) == (
        "60",
        "62",
        "4",
    )


def test_fields_and_max_rows_and_what_staging_reshapes_is_handed_on_whole() -> None:
    recs = list(pages(entry(), fetcher(), fields=["STATE", "POPESTIMATE2020"], max_rows=2))[0].records
    assert len(recs) == 2 and set(recs[0]) == {"STATE", "POPESTIMATE2020"}
    pivot = {"name": "wide_to_long", "hook": "staging",
             "args": {"keep": ["STATE"], "stubs": ["POPESTIMATE"], "key_field": "YEAR",
                      "expected_keys": ["2020", "2021"]}}  # fmt: skip
    (page,) = pages(entry(extensions=[pivot]), fetcher(), fields=["STATE", "YEAR", "POPESTIMATE"])
    assert set(page.records[0]) == set(FILE.decode("latin-1").splitlines()[0].split(","))


def test_publisher_fields_report_drift() -> None:
    assert publisher_fields(entry(), fetcher()) >= {"STNAME", "POPESTIMATE2020", "POPESTIMATE2021"}
    renamed = FILE.replace(b"STNAME", b"STATENAME")
    assert "STNAME" not in publisher_fields(entry(), fetcher(renamed))


@pytest.mark.parametrize(
    "content,match",
    [
        (b"", "no header"),
        (b"A,A\n1,2\n", "repeats a column"),
        (b"A,B\n1\n", "one value per column"),
        (b"A,B\n1,2,3\n", "one value per column"),
    ],
)
def test_malformed_files_are_refused(content: bytes, match: str) -> None:
    with pytest.raises(ValueError, match=match):
        https_csv.read_rows(entry(), content)


@pytest.mark.parametrize(
    "content", [b"x" * 140_000 + b"\n1\n", b"a\n" + b"x" * 140_000 + b"\n"], ids=["header", "row"]
)
def test_a_field_over_the_csv_limit_is_refused_naming_the_source(content: bytes, tmp_path: Path) -> None:
    saved = tmp_path / "file.csv"
    saved.write_bytes(content)
    on_disk = RawFetch(URL, b"", "a" * 64, datetime(2026, 11, 24, tzinfo=UTC), path=saved)
    limit = csv.field_size_limit()
    for get in (fetcher(content), lambda _url: on_disk):  # whole, and read from disk in chunks
        with pytest.raises(ValueError, match="toy_pop: the file couldn't be read as CSV"):
            list(pages(entry(), get))
    with pytest.raises(ValueError, match="toy_pop"):
        publisher_fields(entry(), fetcher(content))
    assert csv.field_size_limit() == limit


def test_source_rules() -> None:
    with pytest.raises(ValidationError, match="https_csv"):
        Source(portal="socrata", host="data.cdc.gov", dataset="x", landing_url="https://a", api_url="https://a",
               encoding="latin-1")  # fmt: skip
    with pytest.raises(ValidationError, match="Extra inputs"):
        entry(reshape={})  # the older load-time pivot is gone: staging pivots (#162)


def test_weekly_series_rules() -> None:
    base = {
        "dataset": "d", "version": "1",
        "dimensions": [{"name": "y", "column": "y", "type": "time", "non_additive": False}, {"name": "w", "column": "w", "type": "time", "non_additive": False},
                       {"name": "c", "column": "c", "type": "categorical", "non_additive": False}],
        "measures": [{"name": "m", "column": "m", "kind": "count"}],
        "metrics": [{"name": "s", "description": "d", "measure": "m", "aggregation": "sum"},
                    {"name": "n", "description": "d", "measure": "m", "aggregation": "none"}],
    }  # fmt: skip
    ok = {"condition": "x", "label": "X", "metric": "s", "measure": "cases", "time_dimension": "y"}
    SemanticModel.model_validate({**base, "series": [{**ok, "week_dimension": "w", "age_dimension": "c"}]})
    for bad in ({**ok, "week_dimension": "c"}, {**ok, "week_dimension": "w", "metric": "n"},
                {**ok, "age_dimension": "nope"}):  # fmt: skip
        with pytest.raises(ValidationError):
            SemanticModel.model_validate({**base, "series": [bad]})


YEARS = [str(y) for y in range(2020, 2026)]


def county_file(years: list[str] = YEARS) -> bytes:
    head = ["SUMLEV", "REGION", "DIVISION", "STATE", "COUNTY", "STNAME", "CTYNAME", "ESTIMATESBASE2020"]
    head += [f"POPESTIMATE{y}" for y in years]
    rows = [["040", "4", "8", "35", "000", "New Mexico", "New Mexico", "100"],
            ["050", "4", "8", "35", "013", "New Mexico", "Do\xf1a Ana County", "60"]]  # fmt: skip
    lines = [head, *([*r, *(str(1000 * n + i) for i in range(len(years)))] for n, r in enumerate(rows, 1))]
    return "".join(",".join(line) + "\n" for line in lines).encode("latin-1")


def test_the_county_load_keeps_the_file_as_laid_out_and_staging_pivots_it(tmp_path: Path) -> None:
    ds = load_registry().get("census_county_pop")
    m = refresh_dataset(ds, tmp_path, fetcher(county_file()))
    assert m.row_count == 2 * 6
    (kept,) = (tmp_path / "raw_records" / ds.id).glob("*.ndjson")
    raw = [json.loads(line) for line in kept.read_text(encoding="utf-8").splitlines()]
    assert len(raw) == 2 and raw[1]["POPESTIMATE2025"] == "2005" and raw[1]["ESTIMATESBASE2020"] == "60"
    assert "YEAR" not in raw[0] and "POPESTIMATE" not in raw[0]
    table = snapshot_dir(tmp_path, ds.id, m.snapshot_id) / "data.parquet"
    got = duckdb.sql(
        f"SELECT county_name, year, population FROM '{table}' WHERE county_fips = '013' ORDER BY year"
    )
    assert got.fetchall() == [("Do\xf1a Ana County", int(y), 2000 + i) for i, y in enumerate(YEARS)]


@pytest.mark.parametrize(
    "years,match",
    [
        ([*YEARS, "2026"], "keys its layout doesn't list"),
        (YEARS[:-1], "no longer has the columns POPESTIMATE2025"),
    ],
    ids=["extra-year", "missing-year"],
)
def test_the_layouts_year_columns_are_required_exactly(tmp_path: Path, years: list[str], match: str) -> None:
    """A missing or extra POPESTIMATE<year> column stops the load, and is never pivoted or left out unseen."""
    ds = load_registry().get("census_county_pop")
    with pytest.raises(ContractLayoutRefused, match=match):
        refresh_dataset(ds, tmp_path, fetcher(county_file(years)))
