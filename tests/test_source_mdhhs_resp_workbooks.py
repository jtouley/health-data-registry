"""MDHHS's seasonal respiratory immunization workbooks (mdhhs_resp_imm_weekly_*) through the real catalog and
tools, read from a private store of made-up lines in the workbooks' layout (hard rule 5)."""

from __future__ import annotations

from typing import Any

import pytest

from health_data_registry import tools
from health_data_registry.query import Engine
from tests.mdhhs_pdf_helpers import fixture_records, private_engine, quality_of

SEASONS = tuple(f"mdhhs_resp_imm_weekly_{s}" for s in ("2023_24", "2024_25", "2025_26", "2026_27"))


@pytest.fixture(scope="module")
def workbooks(tmp_path_factory: pytest.TempPathFactory) -> Engine:
    return private_engine(tmp_path_factory.mktemp("lake"), *SEASONS)


@pytest.mark.parametrize("source", SEASONS)
def test_a_countys_all_ages_coverage_is_read_week_by_week(workbooks: Engine, source: str) -> None:
    out = tools.get_series(
        workbooks.registry, workbooks, condition="influenza vaccination", locations=["Washtenaw County, Michigan"],
        source_id=source, fmt="json",
    )  # fmt: skip
    assert isinstance(out, dict) and "rows" in out, out
    rows: list[dict[str, Any]] = [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]
    assert [(str(r["year"]), r["value"]) for r in rows] == [("2024-11-04", 1.1), ("2024-11-11", 3.3)]


@pytest.mark.parametrize("source", SEASONS)
def test_the_checks_pass_on_the_fixture_and_a_repeated_line_fails(workbooks: Engine, source: str) -> None:
    records = fixture_records(source)
    good = quality_of(workbooks, source, records)
    assert not good.rule_errors and not good.never_ran
    assert [r["test"] for r in good.results if r.get("status") != "pass"] == []
    bad = quality_of(workbooks, source, [*records, records[0]])
    assert any("one_row_per_sheet_line" in r["test"] for r in bad.results if r.get("status") != "pass")
