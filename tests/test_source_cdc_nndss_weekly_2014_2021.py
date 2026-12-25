"""cdc_nndss_weekly_2014_2021 (CDC's per-table NNDSS weekly datasets) through the real catalog, on the made-up
column lists and rows of its transform fixture: a 2015 table with a median, and a 2020 table with numbered fields."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import analysis, tools
from health_data_registry.access import in_scope
from health_data_registry.adapters import LayoutError, PiiTags, adapter_type, guard_page, socrata
from health_data_registry.adapters.row_guard import RowLevelRefused
from health_data_registry.registry import (
    RegistryError,
    RepeatedRows,
    Source,
    _check_repeated_rows,
    _check_step_fields_declared,
)
from health_data_registry.source_config import SocrataConfig, SocrataTable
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
        r for r in fixture_records(DS) if not (r["record_kind"] == "column" and r["table_id"] == "synb-2020")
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


Cells = tuple[str, str, int, int | None, int | None]  # area, condition, week, week's count, year to date


def table(table_id: str, year: int, cells: list[Cells]) -> list[dict[str, Any]]:
    """One made-up weekly table: its column list, then one row per (area, week) holding each condition's figures.
    A (area, condition, week) given twice is printed as a second row, as some of CDC's tables do."""
    conditions = list(dict.fromkeys(c for _, c, *_ in cells))
    ends = ["Current week", "Previous 52 weeks Max", f"Cum {year}", f"Cum {year - 1}"]
    columns = ["Reporting Area", "MMWR Year", "MMWR Week"]
    columns += [f"{c}, {end}{flag}" for c in conditions for end in ends for flag in ("", ", flag")]
    keys = ["reporting_area", "mmwr_year", "mmwr_week", *(f"f{i}" for i in range(len(columns) - 3))]
    records: list[dict[str, Any]] = [
        {
            "record_kind": "column",
            "table_id": table_id,
            "field": field,
            "column_name": name,
            "position": str(i),
            "data_type": "text",
        }
        for i, (field, name) in enumerate(zip(keys, columns, strict=True))
    ]
    printed: list[tuple[str, int, dict[str, str]]] = []
    for area, condition, week, count, to_date in cells:
        first = 3 + conditions.index(condition) * 8
        mine = keys[first : first + 8]
        row = next((r for a, w, r in printed if (a, w) == (area, week) and mine[0] not in r), None)
        if row is None:
            row = {"reporting_area": area, "mmwr_year": str(year), "mmwr_week": str(week)}
            printed.append((area, week, row))
        for field, value in zip(mine[::2], (count, count, to_date, None), strict=True):
            if value is not None:
                row[field] = str(value)
    records += [
        {
            "record_kind": "row",
            "table_id": table_id,
            "publisher_row": json.dumps(row),
            "row_sha256": f"{'a' * 64} {'b' * 64}",
        }
        for _, _, row in printed
    ]
    return records


def held(tmp_path: Path, records: list[dict[str, Any]]) -> Any:
    return built(tmp_path, DS, records)[0]


def test_a_week_printed_twice_is_counted_once_and_differing_figures_are_never_picked(tmp_path: Path) -> None:
    records = table(
        "synr-2014",
        2014,
        [
            ("MICHIGAN", "Gonorrhea", 52, 70, 900),
            ("MICHIGAN", "Gonorrhea", 53, 71, 971),
            ("MICHIGAN", "Gonorrhea", 53, 71, 971),
            ("UNITED STATES", "Gonorrhea", 52, 9, 320000),
            ("UNITED STATES", "Gonorrhea", 53, 8, 331411),
            ("UNITED STATES", "Gonorrhea", 53, 8, 327035),
        ],
    )
    engine = held(tmp_path, records)
    weekly = engine.query_metric(
        DS,
        "weekly_cases",
        filters={"reporting_area": "MICHIGAN", "condition": "Gonorrhea"},
        group_by=["reporting_area", "mmwr_week"],
    )
    assert [r[:3] for r in weekly["rows"]] == [["MICHIGAN", 52, 70], ["MICHIGAN", 53, 71]]
    [mi] = series(engine, condition="Gonorrhea", locations=["Michigan"], year_start=2014, source_id=DS)
    assert mi["value"] == 971
    [us] = series(engine, condition="Gonorrhea", locations=["United States"], year_start=2014, source_id=DS)
    assert us["value"] == 320000  # the last week with one figure, said as such, never one of the two
    assert "327035 and 331411" in us["period_status"] and "not the year total" in us["period_status"]


def test_a_year_read_to_the_calendar_s_last_week_has_ended_with_no_next_table(tmp_path: Path) -> None:
    records = table(
        "synr-2021",
        2021,
        [("MICHIGAN", "Legionellosis", 52, 4, 300), ("MICHIGAN", "Legionellosis", 10, 1, 9)],
    )
    [row] = series(
        held(tmp_path, records),
        condition="Legionellosis",
        locations=["Michigan"],
        year_start=2021,
        source_id=DS,
    )
    assert row["value"] == 300 and row["period_status"].startswith("provisional: as published at year end")


def test_an_area_keeps_its_years_across_the_two_spellings_of_its_name(tmp_path: Path) -> None:
    records = [
        *table("synr-2018", 2018, [("DIST. OF COL.", "Legionellosis", 52, 1, 40)]),
        *table("synr-2019", 2019, [("DISTRICT OF COLUMBIA", "Legionellosis", 52, 1, 50)]),
    ]
    found = series(
        held(tmp_path, records), condition="Legionellosis", locations=["District of Columbia"], source_id=DS
    )
    year_end = {r["year"]: r["value"] for r in found if r["observation_type"] == "year_end_ytd"}
    assert year_end == {2018: 40, 2019: 50}


@pytest.mark.parametrize(
    ("asked", "earlier", "later"),
    [
        (
            "salmonellosis",
            "Salmonellosis",
            "Salmonellosis (excluding Salmonella Typhi infection and Salmonella Paratyphi infection)",
        ),
        ("hepatitis A", "Hepatitis (viral, acute), type A", "Hepatitis A, acute"),
    ],
)
def test_a_question_reaches_the_years_whose_tables_named_the_condition_otherwise(
    tmp_path: Path, asked: str, earlier: str, later: str
) -> None:
    """2016 and 2020 are both answered, with no source named, each under its own year's name."""
    records = [
        *table("synr-2016", 2016, [("MICHIGAN", earlier, 52, 2, 21)]),
        *table("synr-2020", 2020, [("MICHIGAN", later, 53, 3, 31)]),
    ]
    engine = held(tmp_path, records)
    for year, label, count in ((2016, earlier, 21), (2020, later, 31)):
        found = series(engine, condition=asked, locations=["Michigan"], year_start=year, year_end=year)
        assert [(r["condition"], r["value"]) for r in found if r["source_id"] == DS][:1] == [(label, count)]
    row = suggested(f"{asked} in Michigan in 2016", DS)
    assert row is not None and row["can_answer"] == "yes", row


def test_the_printed_us_total_has_a_weekly_series_under_both_of_its_names(tmp_path: Path) -> None:
    records = [
        *table("synr-2017", 2017, [("UNITED STATES", "Pertussis", w, 20, 20 * w) for w in range(13, 25)]),
        *table("synr-2018", 2018, [("UNITED STATES", "Pertussis", w, 10, 10 * w) for w in range(13, 25)]),
        *table("synr-2019", 2019, [("US RESIDENTS", "Pertussis", w, 30, 30 * w) for w in range(17, 21)]),
    ]
    engine = held(tmp_path, records)
    checked = analysis.check_signal(
        registry(),
        engine,
        condition="Pertussis",
        location="United States",
        year=2019,
        week=20,
        source_id=DS,
        fmt="json",
    )
    [row] = read_rows(checked)
    assert row["current_4_week_total"] == 120 and row["historical_mean"] == 60, row


def test_a_source_that_ends_before_the_year_asked_never_makes_a_signal_check_ambiguous(
    tmp_path: Path,
) -> None:
    engine = held(tmp_path, fixture_records(DS))
    out = analysis.check_signal(
        registry(), engine, condition="Legionellosis", location="Michigan", year=2024, week=20, fmt="json"
    )
    assert "ambiguous_condition" not in json.dumps(out, default=str)


def test_a_column_listed_under_another_condition_stops_the_load(tmp_path: Path) -> None:
    records = fixture_records(DS)
    swapped = [
        r
        for r in records
        if r["record_kind"] == "column"
        and r["table_id"] == "synb-2020"
        and r["column_name"].rstrip("†").endswith("Previous 52 weeks Max")
    ]
    assert len(swapped) == 2
    swapped[0]["position"], swapped[1]["position"] = swapped[1]["position"], swapped[0]["position"]
    with pytest.raises(ContractLayoutRefused, match="synb-2020"):
        built(tmp_path, DS, records)


def answers(columns: list[str], body: list[dict[str, str]], fields: list[str] | None = None) -> Any:
    """A listed dataset's column list (titles, with their field names: the titles in lower case unless given) and
    its rows."""

    def fetch(url: str) -> RawFetch:
        named = zip(fields or [c.lower() for c in columns], columns, strict=True)
        meta = {"columns": [{"fieldName": f, "name": c, "dataTypeName": "text"} for f, c in named]}
        return raw_fetch(url, meta if "/api/views/" in url else body)

    return fetch


def read_tables(fetch: Any) -> list[Any]:
    entry = registry().get(DS).entry
    return list(socrata.table_pages(entry, fetch, [SocrataTable(id="aaaa-0001")]))


def assert_flagged_and_refused_live(fetch: Any) -> None:
    pages = read_tables(fetch)
    assert all(guard_page(DS, p, tags=tags()).person_level for p in pages)
    with pytest.raises(RowLevelRefused):
        guard_page(DS, pages[1], live=True, tags=tags())


def test_a_listed_table_of_one_row_per_person_is_flagged_by_the_row_guard() -> None:
    columns = ["case_id", "age", "sex", "onset_date", "city"]
    person = {"case_id": "1", "age": "34", "sex": "F", "onset_date": "2020-01-01", "city": "X"}
    assert_flagged_and_refused_live(answers(columns, [person]))


AGE_GROUPS = [  # one column title and one field name of CDC's, each listed in the contract and tagged not_pii
    "Invasive Pneumococcal disease, Age LT 5, Current week",
    "haemophilus_influenza_invasive_disease_all_ages_all_serotypes_all_ages_all_serotypes_current_week",
]


def tags() -> PiiTags:
    return PiiTags.of(registry().get(DS).contract)


def flagged(columns: list[str]) -> list[bool]:
    pages = read_tables(answers(columns, [{c.lower(): "1" for c in columns}]))
    return [bool(guard_page(DS, p, tags=tags()).person_level) for p in pages]


def test_a_column_tagged_not_pii_in_the_contract_passes() -> None:
    assert set(AGE_GROUPS) <= tags().not_pii
    assert flagged(AGE_GROUPS) == [False, False]


def test_an_untagged_person_level_column_beside_the_tagged_ones_is_still_caught() -> None:
    assert flagged([*AGE_GROUPS, "age", "sex", "onset_date"]) == [True, True]


def test_an_age_column_the_contract_does_not_name_is_still_checked() -> None:
    new = "A new disease, Age LT 5, Current week"  # exact names only: a column CDC adds is not covered
    assert new not in tags().not_pii
    assert flagged([new, "sex"]) == [True, True]


def test_a_listed_table_that_sends_no_rows_stops_the_load() -> None:
    with pytest.raises(LayoutError, match="aaaa-0001"):
        read_tables(answers(["Reporting Area"], []))


def test_only_the_listed_datasets_are_in_the_source_s_scope() -> None:
    entry = registry().get(DS).entry
    own = adapter_type(entry).own_paths(entry)
    listed = "https://data.cdc.gov/resource/rsk8-spa7.json"
    assert in_scope(entry.source, listed, own_paths=own)
    assert not in_scope(entry.source, "https://data.cdc.gov/resource/zzzz-9999.json", own_paths=own)


@pytest.mark.parametrize(
    "extra",
    [
        {"select": "contract"},
        {"ask_by": {"place_field": "s", "place_values": "postal_lower", "date_field": "d"}},
    ],
)
def test_a_setting_that_would_narrow_a_whole_table_read_is_refused(extra: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="tables reads"):
        SocrataConfig.model_validate({"tables": [{"id": "aaaa-0001"}], **extra})


@pytest.mark.parametrize(
    "api_url", ["https://data.cdc.gov/resource", "https://data.cdc.gov/resource/zzzz-9999.json"]
)
def test_a_socrata_source_whose_api_url_is_not_one_listed_dataset_is_refused(api_url: str) -> None:
    source = registry().get(DS).entry.source.model_dump(mode="json", exclude_none=True, exclude_defaults=True)
    assert Source.model_validate(source).api_url.endswith(".json")
    with pytest.raises(ValueError, match="one dataset|listed datasets"):
        Source.model_validate(source | {"api_url": api_url})


def test_a_case_list_under_vague_column_titles_is_still_flagged_by_its_field_names() -> None:
    titles = ["A", "S", "When it began", "Area"]
    row = {"age": "34", "sex": "F", "onset_date": "2020-01-01", "zip": "48201"}
    assert_flagged_and_refused_live(answers(titles, [row], fields=list(row)))


def test_a_swap_between_differently_worded_columns_stops_the_load(tmp_path: Path) -> None:
    """Each condition's maximum column adds ", Confirmed" to the name; swapped, they are still told apart."""
    records = table("synr-2020", 2020, [("MICHIGAN", c, 5, 1, 9) for c in ("Smallpox", "Mumps")])
    maxima = [
        r for r in records if r["record_kind"] == "column" and r["column_name"].endswith("52 weeks Max")
    ]
    for r in maxima:
        condition, measure = r["column_name"].split(", ")
        r["column_name"] = f"{condition}, Confirmed, {measure}"
    assert built(tmp_path, DS, records)[1].row_count == 2
    maxima[0]["position"], maxima[1]["position"] = maxima[1]["position"], maxima[0]["position"]
    with pytest.raises(ContractLayoutRefused, match="synr-2020"):
        built(tmp_path, DS, records)


def test_repeated_rows_is_refused_on_a_model_it_cannot_serve() -> None:
    other = registry().get("ahead_ehe_indicators")
    declared = other.semantic.model_copy(update={"repeated_rows": RepeatedRows()})
    with pytest.raises(RegistryError, match="repeated_rows can't be used"):
        _check_repeated_rows(other.id, other.contract, declared)


def test_rows_are_never_merged_across_a_column_nothing_declares() -> None:
    ds = registry().get(DS)
    assert ds.semantic.repeated_rows is not None
    kept = [c for c in ds.semantic.repeated_rows.may_differ if c != "table_id"]
    declared = ds.semantic.model_copy(update={"repeated_rows": RepeatedRows(may_differ=kept)})
    with pytest.raises(RegistryError, match="may differ in table_id"):
        _check_repeated_rows(DS, ds.contract, declared)


def test_a_field_the_load_adds_must_be_declared_with_its_type() -> None:
    ds = registry().get(DS)
    by_field: dict[str, list[Any]] = {}
    for column in ds.contract.columns:
        by_field.setdefault(column.source_field, []).append(column)
    _check_step_fields_declared(ds.entry, ds.contract, by_field)
    listed = ds.contract.raw_load.metadata
    assert [f for f, _ in listed] == ["record_kind", "position", "publisher_row", "row_sha256"]
    for metadata, refusal in (
        (listed[1:], "adds record_kind"),
        ((("record_kind", "BIGINT"), *listed[1:]), "VARCHAR"),
    ):
        load = replace(ds.contract.raw_load, metadata=metadata)
        with pytest.raises(RegistryError, match=refusal):
            _check_step_fields_declared(ds.entry, replace(ds.contract, raw_load=load), by_field)
