"""The county health departments' disease reports (#1305, #1303) through the real catalog and tools, read from private
stores of made-up rows in each report's layout (hard rule 5; no reuse terms were read, so nothing is published)."""

from __future__ import annotations

from typing import Any

import pytest

from health_data_registry import tools
from health_data_registry.query import Engine
from tests.mdhhs_pdf_helpers import fixture_records, private_engine, quality_of

SOURCES = {
    "jackson_chd_cd_report": "Jackson",
    "lapeer_chd_cd_report": "Lapeer",
    "ionia_chd_cd_report": "Ionia",
    "gtraverse_chd_cd_report": "Grand Traverse",
    "muskegon_ph_cd_report": "Muskegon",
    "stclair_chd_cd_report": "St. Clair",
}


@pytest.fixture(scope="module")
def counties(tmp_path_factory: pytest.TempPathFactory) -> Engine:
    return private_engine(tmp_path_factory.mktemp("lake"), *SOURCES)


def _rows(eng: Engine, source: str, condition: str) -> list[dict[str, Any]]:
    out = tools.get_series(
        eng.registry,
        eng,
        condition=condition,
        locations=[f"{SOURCES[source]} County, Michigan"],
        source_id=source,
        fmt="json",
    )
    assert isinstance(out, dict)
    return [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]


@pytest.mark.parametrize("source", SOURCES)
def test_a_disease_is_asked_for_in_its_county(counties: Engine, source: str) -> None:
    condition = "Chlamydia" if source == "ionia_chd_cd_report" else "Lyme disease"
    assert _rows(counties, source, condition)


@pytest.mark.parametrize("source", SOURCES)
def test_the_checks_pass_on_the_fixture_and_fail_on_a_repeated_line(counties: Engine, source: str) -> None:
    records = fixture_records(source)
    good = quality_of(counties, source, records)
    assert not good.rule_errors and not good.never_ran
    assert [r["test"] for r in good.results if r.get("status") != "pass"] == []
    unread = {**records[0], "row_number": "999", "row_label": "A line nobody has read", "cell_text": "?"}
    failed = {
        r["test"]
        for r in quality_of(counties, source, [*records, records[0], unread]).results
        if r.get("status") != "pass"
    }
    for rule in ("one_row_per_line_and_column", "every_printed_cell_read", "conditions_named"):
        assert any(rule in t for t in failed), rule


def test_a_part_year_is_said_as_one_and_quarters_are_not_counted_as_years(counties: Engine) -> None:
    rows = _rows(counties, "muskegon_ph_cd_report", "Lyme disease")
    assert {r["year"] for r in rows} == {2021, 2022, 2023, 2024, 2025, 2026}
    assert len(rows) == 6  # the four quarter columns of 2026 are no year of their own
    assert "January-March" in str([r for r in rows if r["year"] == 2026])


def test_what_a_department_counts_travels_with_its_figure(counties: Engine) -> None:
    assert "suspect" in str(_rows(counties, "gtraverse_chd_cd_report", "Lyme disease"))
    assert "Michigan Department of Corrections" in str(
        _rows(counties, "jackson_chd_cd_report", "Lyme disease")
    )
