"""The three CDC Lyme disease county tables (data.cdc.gov x5j9-wybp, qtbi-xd4i, 84rx-ksgd) through the real catalog.

CDC splits Lyme disease into 1992-2007, 2008-2021 and 2022 onward because the case definitions changed, so each
table is its own source (cdc_lyme_county_1992_2007, cdc_lyme_county_2008_2021, cdc_lyme_county) and is never
joined to another into one series. Synthetic records only (hard rule 5): the counts are made up; the field names
and labels are the publisher's.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import duckdb
import pytest

from health_data_registry import analysis, quality, tools
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, load_registry
from tests.csv_answer_helpers import rows_of as _rows
from tests.fixture_lake_helpers import built, fixture_records
from tests.source_cdc_lyme_county_helpers import MID, NOW, OLD, RECORDS, ROOT, _lake


@pytest.fixture
def real(tmp_path: Path) -> tuple[Registry, Engine, Path]:
    return _lake(tmp_path, RECORDS)


def _table(out: Any) -> list[dict[str, Any]]:
    assert isinstance(out, dict), out
    return [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]


def test_a_state_question_about_lyme_disease_routes_to_the_three_tables() -> None:
    reg = load_registry(ROOT)
    rows = {
        r["source_id"]: r for r in _rows(tools.suggest_datasets(reg, "Lyme disease cases in Pennsylvania"))
    }
    # No source declares its places yet (#111), so the best a question gets is "unknown" for the place alone.
    for ds in (NOW, MID, OLD):
        assert rows[ds]["can_answer"] == "unknown", rows[ds]
        assert rows[ds]["why"].startswith("this source doesn't declare which places it covers yet"), rows[ds]
        assert ";" not in rows[ds]["why"], rows[ds]


def test_a_question_about_other_countries_is_told_no() -> None:
    reg = load_registry(ROOT)
    rows = {
        r["source_id"]: r for r in _rows(tools.suggest_datasets(reg, "Lyme disease in countries worldwide"))
    }
    for ds in (NOW, MID, OLD):
        assert rows[ds]["can_answer"] == "no"
        assert "not country" in rows[ds]["why"]


def test_a_county_question_is_told_the_series_go_down_to_state_only() -> None:
    """No series reads by county yet (#262), so routing says no rather than a yes no tool can answer."""
    reg = load_registry(ROOT)
    rows = {
        r["source_id"]: r
        for r in _rows(tools.suggest_datasets(reg, "Lyme disease in Lehigh County, Pennsylvania"))
    }
    for ds in (NOW, MID, OLD):
        assert rows[ds]["can_answer"] == "no"
        assert "not county" in rows[ds]["why"]


def test_a_years_question_is_told_which_table_covers_it() -> None:
    reg = load_registry(ROOT)
    rows = {r["source_id"]: r for r in _rows(tools.suggest_datasets(reg, "Lyme disease in Michigan in 2015"))}
    # The place alone is open (no source declares its places yet, #111); the years fit only the middle table.
    assert rows[MID]["can_answer"] == "unknown", rows[MID]
    assert ";" not in rows[MID]["why"], rows[MID]
    assert rows[NOW]["can_answer"] == "no" and rows[OLD]["can_answer"] == "no"


def test_each_era_is_its_own_series_of_case_counts_never_joined(real: tuple[Registry, Engine, Path]) -> None:
    reg, _, _ = real
    found = tools.series_for(reg, "Lyme disease")
    by_source: dict[str, list[str]] = {}
    for ds, s in found:
        by_source.setdefault(ds.id, []).append(s.label)
        assert s.measure == "cases", s.label  # no rate, percent or estimate mixed into a disease question
    # Each era is its own source; another source that prints Lyme case counts (NNDSS's finalized annual Table 2)
    # answers beside them, as cases too, and never joins an era.
    assert {NOW, MID, OLD} <= set(by_source)
    assert set(by_source) - {NOW, MID, OLD} <= {"cdc_nndss_annual_tables"}, by_source
    assert all("2022 onward case definition" in x for x in by_source[NOW])
    assert all("2008-2021 case definition" in x for x in by_source[MID])
    # Before 2008 there was no probable case definition, so no confirmed-and-probable series.
    assert all("probable" not in x for x in by_source[OLD])


def test_a_state_adds_only_its_own_rows_and_the_nation_adds_every_row(
    real: tuple[Registry, Engine, Path],
) -> None:
    reg, eng, _ = real
    state = _table(
        tools.get_series(
            reg, eng, condition="Lyme disease", locations=["Michigan"], source_id=NOW, fmt="json"
        )
    )
    values = {r["condition"]: r["value"] for r in state}
    # Confirmed and probable, suppressed county included: 3 + 2 + 1. The unknown-state row (county 26005) stays out.
    assert values == {
        "Lyme disease cases, confirmed and probable (2022 onward case definition)": 6,
        "Lyme disease cases, confirmed only (2022 onward case definition)": 3,
    }
    nation = _table(tools.get_series(reg, eng, condition="Lyme disease", source_id=NOW, fmt="json"))
    national = [r for r in nation if str(r["location"]).startswith("United States: every reported case")]
    assert [(r["year"], r["value"]) for r in national] == [(2023, 15)]  # 3 + 2 + 1 + 4 + 5


def test_counts_are_summed_and_an_empty_count_is_never_a_zero(real: tuple[Registry, Engine, Path]) -> None:
    reg, eng, _ = real
    out = _table(
        tools.get_series(reg, eng, condition="Lyme disease", locations=["Ohio"], source_id=MID, fmt="json")
    )
    assert out and all(r["value"] is None for r in out)
    assert all("no total" in r["period_status"] for r in out)
    summed = eng.query_metric(MID, "lyme_cases_all", filters={"state": ["MI"]}, group_by=["year"])
    assert "sum(" in summed["sql"]
    assert [r[:2] for r in summed["rows"]] == [[2021, 13]]


def test_the_raw_layer_keeps_every_value_as_sent(real: tuple[Registry, Engine, Path]) -> None:
    """Hard rule 15: the suppressed labels and the 1992 FIPS value outside the codebook are kept exactly as sent."""
    _, _, lake = real
    for ds, sent_rows in RECORDS.items():
        files = list((lake / "raw_records" / ds).glob("*.ndjson"))
        assert len(files) == 1
        kept = [json.loads(line) for line in files[0].read_text(encoding="utf-8").splitlines()]
        for sent, row in zip(sent_rows, kept, strict=True):
            assert {k: row[k] for k in sent} == sent
    assert any(r["fips"] == "42  ." for r in RECORDS[OLD])


ERA = {NOW: (2022, None), MID: (2008, 2021), OLD: (1992, 2007)}
Row = tuple[int, str, str, str, str, str, int | None]


def _rules_on(ds: str, rows: list[Row]) -> quality.QualityReport:
    """The source contract's quality rules, run as the lake runs them, on a typed table of these rows."""
    con = duckdb.connect()
    con.execute(
        "CREATE TABLE t (year BIGINT, state VARCHAR, fips VARCHAR, case_status VARCHAR, sex VARCHAR, "
        "age_cat_yrs VARCHAR, frequency BIGINT)"
    )
    con.executemany("INSERT INTO t VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
    report = quality.run_rules(con, "t", quality.rules_for(load_registry(ROOT).get(ds).contract))
    assert not report.rule_errors, report.rule_errors
    return report


def _status(report: quality.QualityReport) -> dict[str, str]:
    return {str(r["test"]): str(r["status"]) for r in report.results}


@pytest.mark.parametrize("ds", [NOW, MID, OLD])
def test_each_table_passes_its_boundary_years_and_flags_a_year_from_another_era(ds: str) -> None:
    first, last = ERA[ds]
    good: list[Row] = [(first, "MI", "26163", "Confirmed", "Female", "20+", 1)]
    if last is not None:
        good.append((last, "MI", "26163", "Confirmed", "Male", "0-19", 2))
    ok = _rules_on(ds, good)
    assert set(_status(ok).values()) == {"pass"}, ok.results
    assert not ok.blocking
    outside = [first - 1] + ([last + 1] if last is not None else [])
    for year in outside:
        bad = _rules_on(ds, [*good, (year, "MI", "26163", "Confirmed", "Female", "0-19", 1)])
        assert _status(bad)["year_in_this_tables_era"] == "fail", year
        assert not bad.blocking, year


@pytest.mark.parametrize(
    ("ds", "row", "rule"),
    [
        (NOW, (2023, "MI", "26163", "Suspect", "Female", "20+", 1), "case_status_is_confirmed_or_probable"),
        (OLD, (2001, "MI", "26163", "Probable", "Female", "20+", 1), "case_status_is_confirmed"),
        (OLD, (1993, "PA", "42  .", "Confirmed", "Unknown", "Unknown", 1), "fips_is_five_digits_or_a_marker"),
        (
            MID,
            (2015, "suppressed", "26163", "Confirmed", "Female", "20+", 1),
            "state_is_a_postal_code_or_a_marker",
        ),
        (MID, (2015, "MI", "26163", "Confirmed", "F", "20+", 1), "sex_is_a_listed_value"),
        (NOW, (2023, "MI", "26163", "Confirmed", "Female", "65+", 1), "age_group_is_a_listed_value"),
    ],
)
def test_a_label_outside_the_codebook_warns_and_never_blocks(ds: str, row: Row, rule: str) -> None:
    first, _ = ERA[ds]
    report = _rules_on(ds, [(first, "MI", "26163", "Confirmed", "Female", "20+", 1), row])
    status = _status(report)
    assert status[rule] == "warn", report.results
    assert {k for k, v in status.items() if v != "pass"} == {rule}
    assert not report.blocking
    assert any("gave a warning" in c for c in report.caveats())


@pytest.mark.parametrize(
    ("ds", "titles"),
    [(MID, "titled 2008, 2011 and 2017"), (OLD, "titled 1995 (the same as the 1990 one) and 1996")],
)
def test_a_trend_names_the_case_definitions_cdc_has_not_dated(ds: str, titles: str) -> None:
    """CDC gives these definitions a title year and no effective date: get_trend's note names them and says the fit
    may mix definitions, never that one held."""
    reg = load_registry(ROOT)
    note = analysis._case_definition_note(reg.get(ds), [], [])
    assert note.startswith(f"{ds}: CDC lists Lyme disease case definitions {titles}")
    assert "may mix definitions" in note and "assumes the case definition stayed the same" not in note
    # A dated change still splits the fit, and a source with neither keeps the plain assumption.
    assert "split there" in analysis._case_definition_note(reg.get(ds), [(2011, "CSTE 2011")], [2010, 2011])
    assert "assumes the case definition stayed the same" in analysis._case_definition_note(
        reg.get("cdc_haicviz_isa"), [], []
    )


def test_each_dated_change_is_judged_against_the_fitted_years_on_its_own() -> None:
    ds = load_registry(ROOT).get(NOW)
    changes = [(2008, "a"), (2017, "b"), (2030, "c")]
    note = analysis._case_definition_note(ds, changes, [2015, 2018])
    assert "changed in 2017; the trend is split there" in note and "2008" not in note and "2030" not in note
    assert "changed in 2017, and every year fitted" in analysis._case_definition_note(
        ds, changes, [2017, 2019]
    )
    assert analysis._case_definition_note(ds, changes, [2001, 2007]) == ""


@pytest.mark.parametrize("years", [(2022, 2023, 2024, 2025), (2023, 2024, 2025)])
def test_a_trend_from_2022_says_every_year_uses_the_dated_definition(
    tmp_path: Path, years: tuple[int, ...]
) -> None:
    """CDC dates the 2022 definition (high-incidence states report on laboratory evidence alone). No fitted year is
    before it, so a trend names it and never says it was split there, or that one may have been crossed."""
    base = fixture_records(NOW)[0]
    records = [
        base | {"year": str(year), "state": "MI", "frequency": str(40 + n)} for n, year in enumerate(years)
    ]
    engine, _manifest = built(tmp_path, NOW, records)
    out = analysis.get_trend(
        engine.registry,
        engine,
        condition="Lyme disease",
        location="Michigan",
        source_id=NOW,
        fit_on="counts",
        fmt="json",
    )
    assert isinstance(out, dict), out
    notes = " ".join(out["notes"])
    assert "the case definition changed in 2022, and every year fitted uses that definition" in notes
    assert "split there" not in notes and "may mix definitions" not in notes
