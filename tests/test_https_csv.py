"""The https_csv adapter and the catalog rules around it, on a tiny hand-written file (no public data)."""

from __future__ import annotations

import csv
import hashlib
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from health_data_registry.adapters import https_csv, pages, publisher_fields
from health_data_registry.crawl import refresh_dataset
from health_data_registry.quality import PersonLevelFlagged
from health_data_registry.registry import CatalogEntry, SemanticModel, Source, load_registry
from health_data_registry.staging import ContractLayoutRefused
from health_data_registry.store import RawFetch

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


def test_every_column_is_kept_as_published_with_the_raw_bytes() -> None:
    get = fetcher()
    got = list(pages(entry(), get, fields=["STNAME"]))  # the contract's fields never narrow the records
    assert len(got) == 1 and get.calls == [URL]  # one fetch, no paging
    assert got[0].fetch.content == FILE  # raw bytes kept unchanged
    recs = got[0].records
    assert recs == https_csv.records(entry(), FILE) and len(recs) == 3
    assert set(recs[0]) == {"SUMLEV", "STATE", "COUNTY", "STNAME", "CTYNAME", "ESTIMATESBASE2020",
                            "POPESTIMATE2020", "POPESTIMATE2021", "BIRTHS2021"}  # fmt: skip
    assert recs[1]["CTYNAME"] == "Doña Ana County" and recs[1]["POPESTIMATE2021"] == "62"
    assert len(list(pages(entry(), fetcher(), max_rows=2))[0].records) == 2


def test_publisher_fields_report_drift() -> None:
    assert {"STNAME", "POPESTIMATE2020", "BIRTHS2021"} <= publisher_fields(entry(), fetcher())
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


@pytest.mark.parametrize(
    ("years", "match"),
    [
        (range(2020, 2027), "for keys its layout doesn't list"),
        (range(2020, 2025), "no longer has the columns POPESTIMATE2025"),
    ],
)
def test_the_layouts_year_columns_are_required_exactly(tmp_path: Path, years: range, match: str) -> None:
    """Outside review: a renamed, missing or extra POPESTIMATE<year> column fails the load, never pivots."""
    ds = load_registry().get("census_county_pop")
    head = ["SUMLEV", "REGION", "DIVISION", "STATE", "COUNTY", "STNAME", "CTYNAME"]
    lines = [
        [*head, *(f"POPESTIMATE{y}" for y in years)],
        ["040", "3", "5", "26", "000", "Michigan", "Michigan"],
    ]
    lines[1] += ["100"] * len(years)
    body = "".join(",".join(line) + "\n" for line in lines).encode("latin-1")
    with pytest.raises(ContractLayoutRefused, match=match):
        refresh_dataset(ds, tmp_path, fetcher(body))


@pytest.mark.parametrize(("people", "flagged"), [("100", False), ("x", True)])
def test_a_population_table_by_age_and_sex_passes_the_staged_check_on_its_numbers(
    tmp_path: Path, people: str, flagged: bool
) -> None:
    """The staged POPESTIMATE column is a count only where it holds numbers, as the page check has it."""
    ds = load_registry().get("census_state_pop_age")
    head = ["SUMLEV", "REGION", "DIVISION", "STATE", "NAME", "SEX", "ORIGIN", "RACE", "AGE"]
    line = ["040", "3", "5", "26", "Michigan", "1", "1", "1", "34", *([people] * 6)]
    header = [*head, *(f"POPESTIMATE{y}" for y in range(2020, 2026))]
    body = f"{','.join(header)}\n{','.join(line)}\n".encode("latin-1")
    if flagged:
        with pytest.raises(PersonLevelFlagged, match="one row per case"):
            refresh_dataset(ds, tmp_path, fetcher(body))
    else:
        assert refresh_dataset(ds, tmp_path, fetcher(body)).person_level == ""
