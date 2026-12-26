"""MDHHS's Vaccine Preventable Disease Annual Summaries (mdhhs_vpd_annual) through the real catalog and tools, read
from a private store of made-up cells in the reports' layout (hard rule 5; the terms forbid copying)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from health_data_registry import analysis, private, tools
from health_data_registry.query import Engine
from health_data_registry.registry import load_registry
from tests.adapters.helpers import fetch_of
from tests.mdhhs_pdf_helpers import ROOT, fixture_records, private_engine, quality_of

DS = "mdhhs_vpd_annual"


@pytest.fixture(scope="module")
def vpd(tmp_path_factory: pytest.TempPathFactory) -> Engine:
    return private_engine(tmp_path_factory.mktemp("lake"), DS)


def _rows(eng: Engine, condition: str, **asked: Any) -> list[dict[str, Any]]:
    out = tools.get_series(
        eng.registry, eng, condition=condition, locations=["Michigan"], source_id=DS, fmt="json", **asked
    )
    assert isinstance(out, dict)
    return [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]


def test_a_year_two_reports_print_is_answered_from_the_newest(vpd: Engine) -> None:
    got = {r["year"]: r["value"] for r in _rows(vpd, "Pertussis", year_start=2019, year_end=2020)}
    assert got == {2019: 5555, 2020: 4444}  # the 2021 report's, not the 2020 report's


def test_a_note_travels_with_the_count_it_is_about(vpd: Engine) -> None:
    (mumps,) = _rows(vpd, "Mumps", year_start=2019, year_end=2019)
    assert "suspect" in str(mumps)
    (measles,) = _rows(vpd, "Measles", year_start=2025, year_end=2025)
    assert "Confirmed only" in str(measles)


def test_the_checks_pass_on_the_fixture_and_fail_on_a_repeated_line_or_an_under_five_count_too_large(
    vpd: Engine,
) -> None:
    records = fixture_records(DS)
    good = quality_of(vpd, DS, records)
    assert not good.rule_errors and not good.never_ran
    assert [r["test"] for r in good.results if r.get("status") != "pass"] == []
    under = next(r for r in records if r["column_header"].startswith("Cases <"))
    broken = [*records, records[0], {**under, "cell_text": "99,999"}]
    failed = {r["test"] for r in quality_of(vpd, DS, broken).results if r.get("status") != "pass"}
    assert any("one_row_per_report_disease_year_and_age" in t for t in failed)
    assert any("under_five_not_above_all" in t for t in failed)


def test_serotype_b_and_later_years_checks_can_fail(vpd: Engine) -> None:
    records = fixture_records(DS)
    hib = next(r for r in records if r["cell_text"] == "9,020 (2)")
    late = next(r for r in records if r["report_years"] == "2003")
    broken = [
        *records,
        {**hib, "column_header": "Total Cases 2017", "cell_text": "1 (5)"},
        {**late, "column_header": "Total Cases 2004"},
    ]
    failed = {r["test"] for r in quality_of(vpd, DS, broken).results if r.get("status") != "pass"}
    assert any("serotype_b_not_above_cases" in t for t in failed)
    assert any("figures_within_report_years" in t for t in failed)


def test_a_count_keeps_its_class_and_its_remark_together(vpd: Engine) -> None:
    (hib,) = _rows(
        vpd, "Haemophilus influenzae invasive disease, under 15 years", year_start=2019, year_end=2019
    )
    assert "H. influenzae serotype b" in str(hib) and "confirmed and probable" in str(hib)
    (mumps,) = _rows(vpd, "Mumps", year_start=2019, year_end=2019)
    assert "includes Suspect" in str(mumps) and "suspect cases among" in str(mumps)


@pytest.mark.parametrize(
    ("condition", "said"),
    [("Varicella", "Do not compare varicella counts"), ("Mumps", "Do not compare mumps counts")],
)
def test_figures_across_a_change_in_counting_carry_the_warning(
    vpd: Engine, condition: str, said: str
) -> None:
    out = tools.get_series(
        vpd.registry, vpd, condition=condition, locations=["Michigan"], source_id=DS, fmt="json"
    )
    assert said in str(out)


def test_a_count_of_some_ages_is_never_divided_by_everyone() -> None:
    series = load_registry(ROOT).get(DS).semantic.series
    ages = {s.condition: (s.ages.max if s.ages else None) for s in series}
    assert ages["Haemophilus influenzae invasive disease, under 15 years"] == 14
    assert ages["Haemophilus influenzae invasive disease, under 5 years"] == 4
    assert ages["Streptococcus pneumoniae invasive disease, under 5 years"] == 4
    assert ages["Pertussis"] is None


def test_a_row_and_a_trend_say_the_definition_changed(tmp_path: Path) -> None:
    records = fixture_records(DS)
    mumps = next(r for r in records if r["Disease"] == "Mumps" and r["column_header"] == "Total Cases 2003")
    added = [  # made-up counts on both sides of the 2008 change
        {**mumps, "column_header": f"Total Cases {y}", "cell_text": str(y - 1900), "report_years": "2010"}
        for y in (2004, 2005, 2006, 2008, 2009, 2010)
    ]
    reg = load_registry(ROOT)
    private.write_records(
        tmp_path, reg.get(DS), "all", [*records, *added], [fetch_of(mumps["document_url"], DS.encode())]
    )
    eng = Engine(registry=reg, lake=tmp_path, hub=None, fetch_at_run_time=False)
    rows = {r["year"]: str(r) for r in _rows(eng, "Mumps")}
    assert "new classification for mumps" in rows[2019]
    assert "new classification for mumps" not in rows[2003]
    trend = analysis.get_trend(
        reg, eng, condition="Mumps", location="Michigan", year_start=2002, year_end=2010, source_id=DS,
        fit_on="counts", fmt="json",
    )  # fmt: skip
    assert "the case definition changed in 2008" in str(trend)
