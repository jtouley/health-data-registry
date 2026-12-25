"""cdc_nndss_weekly_2014_2021 (CDC's per-table NNDSS weekly datasets) through the real catalog, on the made-up
column lists and rows of its transform fixture: a 2015 table with a median, and a 2020 table with numbered fields."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import tools
from health_data_registry.adapters import socrata
from health_data_registry.source_config import SocrataTable
from health_data_registry.staging import ContractLayoutRefused
from health_data_registry.store import RawFetch
from tests.fixture_lake_helpers import built, fixture_records, passing, raw_fetch, registry, series, suggested
from tests.fixture_lake_helpers import rows as read_rows

DS = "cdc_nndss_weekly_2014_2021"


def rows(tmp_path: Path, records: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    engine = built(tmp_path, DS, records)[0]
    sql = f"SELECT * FROM {DS}"  # noqa: S608 - a fixed source id
    return read_rows(tools.query_sql(engine, sql, fmt="json"))


def find(found: list[dict[str, Any]], area: str, condition: str, week: int) -> dict[str, Any]:
    [row] = [
        r for r in found if (r["reporting_area"], r["condition"], r["mmwr_week"]) == (area, condition, week)
    ]
    return row


def test_a_question_about_an_earlier_year_finds_this_source() -> None:
    row = suggested("legionellosis cases in Michigan in 2015", DS)
    assert row is not None and row["can_answer"] != "no", row


def test_every_published_cell_lands_beside_its_own_flag(tmp_path: Path) -> None:
    engine = passing(tmp_path, DS)
    [row] = series(engine, condition="Legionellosis", locations=["Michigan"], year_start=2015, source_id=DS)
    assert row["value"] == 31  # the year-to-date count at the last week, never the weeks added up


def test_each_column_is_read_from_the_publisher_s_own_name(tmp_path: Path) -> None:
    found = rows(tmp_path)
    assert len(found) == 24  # 12 publisher rows, two conditions each
    michigan = find(found, "MICHIGAN", "Legionellosis", 10)
    assert [michigan[c] for c in ("week_cases", "median_52_week", "max_52_week")] == [3, 3, 4]
    assert [michigan[c] for c in ("ytd_cases", "prior_year_ytd_cases")] == [30, 30]
    assert michigan["cumulative_year"] == 2015
    # Footnote marks leave the condition's name; a missing comma still reads; numbered fields pair by position.
    syphilis = find(found, "TOTAL", "Syphilis, Primary and secondary", 5)
    assert [syphilis[c] for c in ("week_cases", "max_52_week", "ytd_cases")] == [9, 12, 90]
    assert syphilis["prior_year_ytd_cases"] == 80 and syphilis["median_52_week"] is None
    flu = find(found, "MICHIGAN", "Influenza-associated pediatric mortality", 5)
    assert flu["week_cases"] is None and flu["week_cases_flag"] == "-"
    assert flu["max_52_week"] is None and flu["max_52_week_flag"] == "NC"


def with_column(change: dict[str, str]) -> list[dict[str, Any]]:
    records = fixture_records(DS)
    target = next(r for r in records if r["record_kind"] == "column" and r["field"] == "syphilis_primary_2")
    target.update(change)
    return records


@pytest.mark.parametrize(
    "change", [{"column_name": "Syphilis, Primary and secondary, Median age"}, {"data_type": "point"}]
)
def test_a_column_the_names_don_t_explain_stops_the_load(tmp_path: Path, change: dict[str, str]) -> None:
    with pytest.raises(ContractLayoutRefused, match="dataset synb-2020"):
        built(tmp_path, DS, with_column(change))


def test_a_dataset_with_rows_and_no_column_list_stops_the_load(tmp_path: Path) -> None:
    records = [
        r
        for r in fixture_records(DS)
        if not (r["record_kind"] == "column" and r["nndss_table"] == "synb-2020")
    ]
    with pytest.raises(ContractLayoutRefused, match="staging made"):
        built(tmp_path, DS, records)


def test_a_total_that_does_not_add_up_is_warned_about_and_kept(tmp_path: Path) -> None:
    records = fixture_records(DS)
    total = next(r for r in records if r["record_kind"] == "row" and '"TOTAL"' in r["publisher_row"])
    cells = json.loads(total["publisher_row"])
    total["publisher_row"] = json.dumps({**cells, "syphilis_primary": "99"})
    manifest = built(tmp_path, DS, records)[1]
    assert manifest.quality is not None
    status = {r["test"]: r["status"] for r in manifest.quality["results"]}
    assert status["total_matches_areas"] == "warn" and manifest.quality["rule_errors"] == []
    assert manifest.row_count == 24


def test_each_listed_dataset_is_read_as_its_column_list_and_its_rows_as_sent() -> None:
    """Both answers of each dataset in turn; a row stays whole, and names the two responses it was read from."""
    asked: list[str] = []
    cells = {"reporting_area": "MICHIGAN", "a_current_week": "3"}

    def fetch(url: str) -> RawFetch:
        asked.append(url)
        meta = {
            "columns": [{"fieldName": "a_current_week", "name": "A, Current week", "dataTypeName": "number"}]
        }
        return raw_fetch(url, meta if "/api/views/" in url else [cells])

    tables = [SocrataTable(id="aaaa-0001"), SocrataTable(id="bbbb-0002", mmwr_year=2019)]
    pages = list(socrata.table_pages(registry().get(DS).entry, fetch, tables))

    assert [p.records[0]["record_kind"] for p in pages] == ["column", "row", "column", "row"]
    row = pages[1].records[0]
    assert json.loads(row["publisher_row"]) == cells
    assert row["row_sha256"] == f"{pages[0].fetch.sha256} {pages[1].fetch.sha256}"
    assert "/api/views/aaaa-0001.json" in asked[0] and "%24select" not in asked[1]
    assert "mmwr_year%3D%272019%27" in asked[3] and "where" not in asked[1]
