"""CDC's dated phenotype definition changes for NHSN antimicrobial resistance (#1271): declared in the contract
from CDC's change log, and said by every answer that sets figures from both sides of a change together."""

from __future__ import annotations

from typing import Any

import pytest

from health_data_registry import analysis, tools
from health_data_registry.query import Engine
from tests import nhsn_ar_helpers
from tests.live_only_helpers import csv_rows
from tests.nhsn_ar_helpers import CEFEPIME, DS, KLEBSIELLA, MRSA, REG

CHANGED = "E. aerogenes was removed from the phenotype definition"
ar_eng = nhsn_ar_helpers.ar_eng


def _text(out: Any) -> str:
    return out if isinstance(out, str) else str(out.render("csv"))


def test_every_declared_change_is_of_a_phenotype_the_contract_matches() -> None:
    declared = analysis.contract_property(REG.get(DS), analysis.CASE_DEFINITIONS)
    labels = {d["condition"] for d in declared}
    assert len(labels) == 19
    assert labels <= set(REG.get(DS).entry.conditions.labels)


def test_one_phenotype_can_change_in_several_years() -> None:
    years = [y for y, _ in analysis.case_definition_years(REG.get(DS), KLEBSIELLA)]
    assert years == [2020, 2021, 2025]


def test_comparing_across_a_change_says_so_in_cdcs_words(ar_eng: Engine) -> None:
    out = analysis.compare_rates(
        REG, ar_eng, condition=CEFEPIME, location="United States", year=2020, other_year=2019
    )
    assert "the case definition changed in 2020, between the two years compared" in _text(out)
    assert CHANGED in _text(out)


@pytest.mark.parametrize(("condition", "other_year"), [(CEFEPIME, 2020), (MRSA, 2019)])
def test_comparing_within_one_definition_says_nothing(
    ar_eng: Engine, condition: str, other_year: int
) -> None:
    out = analysis.compare_rates(
        REG, ar_eng, condition=condition, location="United States", year=2025, other_year=other_year
    )
    assert csv_rows(out)
    assert "case definition changed" not in _text(out)


def test_a_percent_trend_across_a_change_shows_the_latest_definitions_trend_beside(ar_eng: Engine) -> None:
    out = analysis.get_trend(REG, ar_eng, condition=CEFEPIME, location="United States")
    whole, latest = csv_rows(out)
    assert whole["period"] == "2011 to 2025" and "across the definition change in 2020" in whole["change_is"]
    assert latest["period"] == "2020 to 2025" and "since the change in 2020" in latest["change_is"]
    assert float(latest["change"]) == pytest.approx(0.2)
    assert "Beside it is the trend from 2020 onwards" in _text(out) and CHANGED in _text(out)


def test_a_latest_definition_too_short_for_a_trend_is_said_and_the_last_full_stretch_is_beside(
    ar_eng: Engine,
) -> None:
    out = analysis.get_trend(REG, ar_eng, condition=KLEBSIELLA, location="United States")
    whole, beside = csv_rows(out)
    assert whole["period"] == "2011 to 2025" and beside["period"] == "2021 to 2024"
    assert "Since the latest change (2025) there is 1 figure" in _text(out)


@pytest.mark.parametrize(("condition", "start"), [(CEFEPIME, 2020), (MRSA, 2011)])
def test_a_trend_within_one_definition_says_nothing(ar_eng: Engine, condition: str, start: int) -> None:
    out = analysis.get_trend(REG, ar_eng, condition=condition, location="United States", year_start=start)
    assert len(csv_rows(out)) == 1
    assert "case definition changed" not in _text(out)


def test_get_series_says_a_change_only_when_the_years_shown_cross_it(ar_eng: Engine) -> None:
    def said(condition: str, start: int, end: int) -> str:
        return _text(
            tools.get_series(
                REG,
                ar_eng,
                condition=condition,
                locations=["United States"],
                year_start=start,
                year_end=end,
                source_id=DS,
            )  # fmt: skip
        )

    assert CHANGED in said(CEFEPIME, 2018, 2025)
    assert "case definition changed" not in said(CEFEPIME, 2020, 2025)
    assert "case definition changed" not in said(MRSA, 2011, 2025)


def test_query_sql_reading_a_changed_phenotype_carries_the_change(ar_eng: Engine) -> None:
    sql = f"SELECT year, percent_resistant FROM {DS} WHERE phenotype = '{CEFEPIME}' AND event_type = 'CAUTI'"
    assert CHANGED in _text(tools.query_sql(ar_eng, sql))
    assert "definition of" not in _text(tools.query_sql(ar_eng, sql.replace(CEFEPIME, MRSA)))


def test_query_sql_showing_many_changed_phenotypes_says_each(ar_eng: Engine) -> None:
    labels = sorted(
        {d["condition"] for d in analysis.contract_property(REG.get(DS), analysis.CASE_DEFINITIONS)}
    )[:6]
    quoted = ", ".join(f"'{x}'" for x in labels)
    text = _text(tools.query_sql(ar_eng, f"SELECT phenotype FROM {DS} WHERE phenotype IN ({quoted})"))
    assert all(f"definition of '{label}' changed" in text for label in labels)


def test_a_change_is_never_shown_as_a_rows_case_definition(ar_eng: Engine) -> None:
    out = tools.get_series(
        REG, ar_eng, condition=KLEBSIELLA, locations=["United States"], year_start=2019, year_end=2025,
        source_id=DS,
    )  # fmt: skip
    assert {r["case_definition"] for r in csv_rows(out)} == {""}
    assert "K. aerogenes were added" in _text(out)


def test_the_gbd_aligned_rows_say_the_same_change(ar_eng: Engine) -> None:
    out = tools.get_aligned_with_gbd(
        REG, ar_eng, condition=CEFEPIME, locations=["United States"], year_start=2018, year_end=2025
    )
    assert CHANGED in _text(out)


@pytest.mark.parametrize(
    ("where", "said"),
    [
        ("year = 2025", False),
        ("year >= 2020", False),
        ("year BETWEEN 2011 AND 2019", False),
        ("year IN (2019, 2020)", True),
        ("year > 2018", True),
        ("year < 2019 OR year > 2021", True),
    ],
)
def test_query_sql_says_a_change_only_between_the_years_read(ar_eng: Engine, where: str, said: bool) -> None:
    sql = f"SELECT percent_resistant FROM {DS} WHERE phenotype = '{CEFEPIME}' AND {where}"
    assert (CHANGED in _text(tools.query_sql(ar_eng, sql))) is said


def test_query_sql_picking_a_phenotype_by_pattern_carries_the_change(ar_eng: Engine) -> None:
    sql = f"SELECT year, percent_resistant FROM {DS} WHERE phenotype ILIKE 'cefepime%'"
    assert CHANGED in _text(tools.query_sql(ar_eng, sql))


# Cefepime-resistant Enterobacter's all-groups rows of the synthetic lake, one a year.
_ALL_GROUPS = (
    f"phenotype = '{CEFEPIME}' AND event_type = 'All Infectious Event Type Data' AND age_category = 'All Ages Data' "
    "AND sex = 'All Sexes (total)' AND facility = 'All Facility Data'"
)
_PICK = f"SELECT percent_resistant FROM {DS} WHERE {_ALL_GROUPS}"


@pytest.mark.parametrize(
    "sql",
    [
        f"SELECT max(CASE WHEN year = 2019 THEN percent_resistant END) AS a, "
        f"max(CASE WHEN year = 2025 THEN percent_resistant END) AS b FROM {DS} WHERE {_ALL_GROUPS}",
        f"{_PICK} AND year = 2019 UNION ALL {_PICK} AND year = 2025",
        f"SELECT max(year) AS year, avg(percent_resistant) AS m FROM {DS} WHERE {_ALL_GROUPS}",
    ],
    ids=["pivot", "union", "average"],
)
def test_query_sql_setting_both_sides_of_a_change_together_says_it(ar_eng: Engine, sql: str) -> None:
    assert CHANGED in _text(tools.query_sql(ar_eng, sql))


def test_query_sql_says_no_change_of_a_phenotype_its_pattern_leaves_out(ar_eng: Engine) -> None:
    sql = f"SELECT percent_resistant FROM {DS} WHERE phenotype NOT ILIKE 'cefepime%' AND phenotype = '{MRSA}'"
    assert CHANGED not in _text(tools.query_sql(ar_eng, sql))
