"""A condition label the contract renames (renamedLabels) is read under every spelling it declares, by a named series
and a generic one alike, and rows of two spellings are never added together. Synthetic rows only (hard rule 5)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from health_data_registry import tools
from health_data_registry.query import Engine
from health_data_registry.registry import Registry
from tests.conftest import CATALOG, CONTRACT, RECORDS, SEMANTIC
from tests.nrevss_helpers import enteric_record, series_values
from tests.toy_lake_helpers import toy_lake

RAW = "Q_fever"
SHOWN = "Q fever, Acute"
ENTERIC = "cdc_nrevss_enteric_positivity"
VOCAB = CATALOG.replace(
    "contract: contracts/",
    "conditions:\n  dimension: condition\n  source: toy codebook (synthetic)\n"
    "  labels: [Legionellosis, Syphilis, Tularemia, 'Q fever, Acute']\ncontract: contracts/",
)
GENERIC = """\
generic_series:
  - metric: case_count
    measure: cases
    location_dimension: state
    time_dimension: year
"""
RENAMED = CONTRACT.replace(
    "{property: sourceField, value: label}",
    "{property: sourceField, value: label}, {property: renamedLabels, value: {Q_fever: 'Q fever, Acute'}}",
)


WHOLE = "Each row holds only what was published under that spelling, so it may not be the whole figure"
WEEKLY_CONTRACT = (
    RENAMED
    + """\
      - name: week
        physicalType: INTEGER
        logicalType: integer
        description: MMWR week.
        customProperties: [{property: role, value: dimension}]
"""
)
BY_WEEK = SEMANTIC.replace(
    "measures:",
    "  - {name: week, column: week, type: time, non_additive: false}\nmeasures:",
)
# The toy count read as published, and as a running total along the weeks.
WEEKLY_SEMANTIC = BY_WEEK.replace(
    "metrics:\n",
    "metrics:\n  - {name: case_rows, description: Cases as published, measure: cases, aggregation: none, "
    "exclude_total_rows: true, uncertainty: none, uncertainty_reason: toy}\n",
)
RUNNING_SEMANTIC = (
    BY_WEEK.replace(
        "non_additive: false}\nmeasures", "non_additive: true, non_additive_reason: running total}\nmeasures"
    )
    .replace("kind: count", "kind: running_count")
    .replace(
        "measure: cases, aggregation: sum", "measure: cases, aggregation: cumulative_latest, order_by: week"
    )
)


def _week(label: str, week: str, cases: str) -> dict[str, str]:
    return {**_row(label, "2023", cases), "week": week}


def _row(label: str, year: str, cases: str) -> dict[str, str]:
    return {"states": "OHIO", "year": year, "label": label, "m1": cases, "m2": ""}


def _toy(tmp_path: Path, *rows: dict[str, str]) -> tuple[Registry, Engine]:
    assert RENAMED != CONTRACT
    return toy_lake(
        tmp_path, catalog=VOCAB, contract=RENAMED, semantic=SEMANTIC + GENERIC, records=[*RECORDS, *rows]
    )


def _series(reg: Registry, eng: Engine, condition: str) -> list[tuple[int, int]]:
    out: Any = tools.get_series(reg, eng, condition=condition, locations=["Ohio"], fmt="json")
    return sorted((r[1], r[2]) for r in out["rows"])


@pytest.mark.parametrize("asked", ["enteric adenovirus", "enteric adenovirus infection"])
def test_either_wording_reads_the_rows_cdc_publishes(tmp_path: Path, asked: str) -> None:
    records = [
        enteric_record("Enteric_Adenovirus", "National", "2.0"),
        enteric_record("Norovirus", "National", "9.0"),
    ]
    got, answer = series_values(tmp_path, ENTERIC, records, asked, ["United States"])
    assert got == [("United States", "2024-01-06", 2.0)], answer
    # One spelling in the file: nothing to tell apart, and no spelling CDC didn't use is named.
    assert "virus: Enteric" not in answer and "Rows published as" not in answer
    assert "Enteric_Adenovirus' and" not in answer


@pytest.mark.parametrize("asked", ["enteric adenovirus", "enteric adenovirus infection"])
def test_two_spellings_in_one_week_are_each_shown(tmp_path: Path, asked: str) -> None:
    records = [
        enteric_record("Enteric_Adenovirus", "National", "2.0"),
        enteric_record("Enteric adenovirus", "National", "3.0"),
    ]
    got, answer = series_values(tmp_path, ENTERIC, records, asked, ["United States"])
    assert [g[2] for g in got] == [2.0, 3.0], answer
    assert "virus: Enteric_Adenovirus" in answer and "virus: Enteric adenovirus" in answer
    # One order of the two, whichever wording asked.
    assert (
        "Rows published as 'Enteric adenovirus' and 'Enteric_Adenovirus' are read as one condition." in answer
    )
    assert WHOLE in answer


def test_a_generic_series_reads_a_renamed_labels_raw_rows(tmp_path: Path) -> None:
    reg, eng = _toy(tmp_path, _row(RAW, "2022", "4"), _row(SHOWN, "2023", "6"))
    assert _series(reg, eng, "Q fever, Acute") == [(2022, 4), (2023, 6)]


def test_counts_under_two_spellings_in_one_year_are_not_added(tmp_path: Path) -> None:
    reg, eng = _toy(tmp_path, _row(RAW, "2023", "4"), _row(SHOWN, "2023", "6"))
    assert _series(reg, eng, "Q fever, Acute") == [(2023, 4), (2023, 6)]


def test_a_rename_between_periods_is_said_without_calling_either_figure_part(tmp_path: Path) -> None:
    reg, eng = _toy(tmp_path, _row(RAW, "2022", "4"), _row(SHOWN, "2023", "6"))
    out = eng.query_metric("toy_cases", "case_count", filters={"condition": SHOWN}, group_by=["year"])
    assert "are read as one condition." in out["method"] and WHOLE not in out["method"]


def test_a_running_total_renamed_within_a_year_is_two_part_figures(tmp_path: Path) -> None:
    rows = [_week(RAW, "10", "4"), _week(SHOWN, "20", "9")]
    reg, eng = toy_lake(
        tmp_path, catalog=VOCAB, contract=WEEKLY_CONTRACT, semantic=RUNNING_SEMANTIC, records=rows
    )
    out = eng.query_metric("toy_cases", "case_count", filters={"condition": SHOWN}, group_by=["year"])
    at = {c: i for i, c in enumerate(out["columns"])}
    assert [(r[at["case_count"]], r[at["breakdown_condition"]]) for r in out["rows"]] == [
        (9, SHOWN),
        (4, RAW),
    ]
    assert WHOLE in out["method"]


def test_rows_keep_the_group_then_breakdown_order_with_the_spelling_last(tmp_path: Path) -> None:
    # The later week has the lower figure and the earlier spelling, so ordering by value or spelling would differ.
    reg, eng = toy_lake(
        tmp_path,
        catalog=VOCAB,
        contract=WEEKLY_CONTRACT,
        semantic=WEEKLY_SEMANTIC,
        records=[_week(RAW, "20", "1"), _week(SHOWN, "10", "8"), _week(RAW, "10", "9")],
    )
    for group_by, want in (
        ([], [(10, SHOWN), (10, RAW), (20, RAW)]),
        (["week"], [(10, SHOWN), (10, RAW), (20, RAW)]),
    ):
        out = eng.query_metric("toy_cases", "case_rows", filters={"condition": SHOWN}, group_by=group_by)
        at = {c: i for i, c in enumerate(out["columns"])}
        week = at.get("week", at.get("breakdown_week"))
        assert [(r[week], r[at["breakdown_condition"]]) for r in out["rows"]] == want, out["sql"]


def test_a_total_over_no_group_has_a_row_only_for_a_spelling_the_table_holds(tmp_path: Path) -> None:
    reg, eng = _toy(tmp_path, _row(RAW, "2023", "4"))
    out = eng.query_metric("toy_cases", "case_count", filters={"condition": SHOWN})
    at = {c: i for i, c in enumerate(out["columns"])}
    assert [(r[at["case_count"]], r[at["breakdown_condition"]]) for r in out["rows"]] == [(4, RAW)]


def test_a_label_with_no_rename_is_filtered_as_before(tmp_path: Path) -> None:
    reg, eng = _toy(tmp_path, _row("Tularemia", "2023", "5"))
    assert _series(reg, eng, "Tularemia") == [(2023, 5)]
    out = eng.query_metric("toy_cases", "case_count", filters={"condition": "Tularemia"}, group_by=["year"])
    assert "UNION" not in out["sql"] and "breakdown_condition" not in out["columns"]


def test_values_beside_a_renamed_label_are_read_from_both_spellings(tmp_path: Path) -> None:
    reg, eng = _toy(tmp_path, _row(RAW, "2022", "4"), _row(SHOWN, "2023", "6"))
    held = eng.distinct_values("toy_cases", "year", {"condition": SHOWN}, metric="case_count")
    assert sorted(held) == [2022, 2023]
