"""ABCs case and death counts for the United States, in the years CDC's reports call them national estimates
(semantic place_confirmed_years), and today's caution outside them. Made-up rows."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from health_data_registry import analysis, tools
from health_data_registry.query import Engine
from health_data_registry.registry import Series
from tests.fixture_lake_helpers import built, registry
from tests.release_blockers_helpers import rows
from tests.source_cdc_abcs_group_a_strep_helpers import BUG, COUNT, DS

UNSAID = "it is not shown as the figure for the United States, since the publisher does not say that it is"
ESTIMATE = "CDC's national estimate for the United States: an estimate, not a reported count"


def _count(year: int, group: str, value: int) -> dict[str, str]:
    """One made-up count row of CDC's table."""
    return {
        "year": str(year), "value": str(value), "units": COUNT, "bacteria": BUG,
        "topic": "Number of cases and deaths", "viewby": "ALL", "viewby2": group,
    }  # fmt: skip


@pytest.fixture
def abcs_engine(tmp_path: Path) -> Engine:
    years = (2019, 2020, 2021, 2022)
    cases = [_count(y, "Total cases", y) for y in years]
    return built(tmp_path, DS, cases + [_count(y, "Number of deaths", y - 1900) for y in years])[0]


def _ask(engine: Engine, start: int, end: int, **more: Any) -> dict[str, Any]:
    out = tools.get_series(
        engine.registry, engine, condition=BUG, source_id=DS, locations=["United States"], year_start=start,
        year_end=end, fmt="json", **more,
    )  # fmt: skip
    assert isinstance(out, dict)
    return out


def test_a_confirmed_year_is_answered_as_an_estimate_with_its_report(abcs_engine: Engine) -> None:
    out = _ask(abcs_engine, 2021, 2021, measure="cases")
    (row,) = rows(out)
    assert (row["location"], row["value"]) == ("United States (national estimate)", 2021)
    assert ESTIMATE in row["period_status"]
    notes = " ".join(out["notes"])
    assert "CDC calls the 2021 figures of" in notes and "GAS_Surveillance_Report_2021.pdf" in notes
    assert UNSAID not in notes


def test_a_year_outside_keeps_the_caution_and_each_measure_keeps_its_own_years(abcs_engine: Engine) -> None:
    # No 2020 case figure for the nation: the nearest figures held come back, saying first what differs.
    first = _ask(abcs_engine, 2020, 2020, measure="cases")["notes"][0]
    assert first.startswith("NOT EXACTLY WHAT WAS ASKED.") and UNSAID in first
    assert "CDC calls the 2021 to 2024 figures for cases national estimates for the United States." in first
    both = _ask(abcs_engine, 2020, 2020)
    assert [(r["measure"], r["value"]) for r in rows(both)] == [("deaths", 120)]
    assert any("cases (ABCs, rounded)', for 2020: " + UNSAID in n for n in both["notes"])


def test_a_range_says_which_years_are_which(abcs_engine: Engine) -> None:
    out = _ask(abcs_engine, 2019, 2022, measure="cases")
    assert [(r["year"], r["value"]) for r in rows(out)] == [(2021, 2021), (2022, 2022)]
    notes = " ".join(out["notes"])
    assert "CDC calls the 2021 to 2022 figures" in notes and "for 2019 to 2020: " + UNSAID in notes


def test_a_question_naming_no_place_still_marks_the_estimated_years(abcs_engine: Engine) -> None:
    out = tools.get_series(
        abcs_engine.registry, abcs_engine, condition=BUG, source_id=DS, measure="cases", fmt="json"
    )
    assert isinstance(out, dict)
    said = {r["year"]: ESTIMATE in r["period_status"] for r in rows(out)}
    assert said == {2019: False, 2020: False, 2021: True, 2022: True}


def test_a_rate_question_works_nothing_out_and_does_not_deny_what_cdc_says(abcs_engine: Engine) -> None:
    out = analysis.get_rate(
        abcs_engine.registry, abcs_engine, condition=BUG, year=2022, locations=["United States"], source_id=DS
    )
    text = str(out)
    assert "CDC's national estimates for the United States (2021 to 2024) are shown by get_series" in text
    assert "not used as the figure for the United States, since" not in text


@pytest.mark.parametrize(
    "change",
    [
        {"first": 2024, "last": 2023},
        {"sources": {2023: "https://www.cdc.gov/a.pdf"}},
        {"place": "Ohio"},
    ],
)
def test_a_declaration_that_does_not_hold_fails_to_load(change: dict[str, Any]) -> None:
    (series,) = [s for s in registry().get(DS).semantic.series if s.measure == "cases"]
    fields = series.model_dump(exclude_unset=True)
    fields["place_confirmed_years"] |= change
    with pytest.raises(ValidationError, match="place_confirmed_years"):
        Series(**fields)


def test_every_abcs_count_series_that_leaves_the_nation_unconfirmed_declares_its_years() -> None:
    declared = {
        (ds.id, s.measure): (c.first, c.last)
        for ds in registry()
        for s in ds.semantic.series
        if (c := s.place_confirmed_years)
    }
    assert declared == {
        ("cdc_abcs_group_a_strep", "cases"): (2021, 2024),
        ("cdc_abcs_group_a_strep", "deaths"): (2020, 2024),
        ("cdc_abcs_meningococcal", "cases"): (2020, 2024),
        ("cdc_abcs_meningococcal", "deaths"): (2020, 2024),
        ("cdc_abcs_pneumococcal", "cases"): (2020, 2024),
        ("cdc_abcs_pneumococcal", "deaths"): (2020, 2024),
    }


def test_a_state_asked_beside_the_nation_gets_no_figure(abcs_engine: Engine) -> None:
    out = tools.get_series(
        abcs_engine.registry, abcs_engine, condition=BUG, source_id=DS, measure="cases", locations=["Michigan", "US"],
        year_start=2022, year_end=2022, fmt="json",
    )  # fmt: skip
    assert isinstance(out, dict)
    assert [r["location"] for r in rows(out)] == ["United States (national estimate)"]
    assert any("so nothing is shown for Michigan." in n for n in out["notes"])


def test_the_gbd_aligned_rows_carry_the_estimate_and_no_call(abcs_engine: Engine) -> None:
    out = tools.get_aligned_with_gbd(
        abcs_engine.registry, abcs_engine, condition=BUG, locations=["United States"], year_start=2022, year_end=2022,
        fmt="json",
    )  # fmt: skip
    assert isinstance(out, dict)
    aligned = rows(out)
    assert aligned and all(ESTIMATE in r["period_status"] and not r["suggested_gbd_call"] for r in aligned)
    assert any("national estimates for the United States" in n for n in out["notes"])
