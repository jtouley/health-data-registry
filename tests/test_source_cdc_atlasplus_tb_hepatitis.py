"""CDC AtlasPlus tuberculosis and acute viral hepatitis through the real catalog, on the made-up records of their
transform fixtures (the ids and labels are AtlasPlus's)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from health_data_registry import analysis, tools
from tests.fixture_lake_helpers import built, registry, series, suggested

TB, HEP = "cdc_atlasplus_tb", "cdc_atlasplus_hepatitis"


def _cases(tmp_path: Path, ds: str, condition: str, **ask: Any) -> list[tuple[int, int]]:
    engine, _ = built(tmp_path, ds)
    rows = series(engine, condition=condition, locations=["Michigan"], source_id=ds, measure="cases", **ask)
    return sorted((r["year"], r["value"]) for r in rows)


@pytest.mark.parametrize(
    ("question", "ds"),
    [
        ("tuberculosis rate in Michigan since 2000", TB),
        ("acute hepatitis C by race in the United States", HEP),
        ("acute hepatitis B by age group in the United States", HEP),
        ("acute hepatitis C by sex in the United States", HEP),
        ("history of acute hepatitis B in Michigan", HEP),
    ],
)
def test_a_plain_question_finds_the_source(question: str, ds: str) -> None:
    row = suggested(question, ds)
    assert row is not None and row["can_answer"] != "no", row


def test_a_plain_state_question_for_a_recent_year_goes_to_one_source() -> None:
    """HepTracker holds the same state figures from 2011, so AtlasPlus hepatitis stays out unless asked for."""
    found = {d.id for d, _ in tools.series_for(registry(), "hepatitis B", measure="cases")}
    assert "cdc_heptracker" in found and HEP not in found


def test_an_early_state_year_is_told_where_it_is(tmp_path: Path) -> None:
    engine, _ = built(tmp_path, HEP)
    out = tools.get_series(
        registry(), engine, condition="hepatitis B", locations=["Michigan"], year_start=2005, year_end=2005,
        fmt="json",
    )  # fmt: skip
    assert "AtlasPlus" in str(out), out


@pytest.mark.parametrize("asked", ["Tuberculosis", "TB", "tuberculosis cases"])
def test_a_tuberculosis_question_gets_the_total_and_not_a_birth_status_part(
    tmp_path: Path, asked: str
) -> None:
    assert _cases(tmp_path, TB, asked) == [(2022, 150), (2023, 160)]


@pytest.mark.parametrize(
    ("asked", "cases"),
    [
        ("US-born tuberculosis", [64]),
        ("tuberculosis in U.S.-born people", [64]),
        ("foreign-born tuberculosis", [96]),
        ("non-US-born TB", [96]),
        ("non-U.S.-born tuberculosis cases", [96]),
        ("tuberculosis born outside the US", [96]),
        ("tuberculosis by country of birth", [64, 96]),
    ],
)
def test_a_birth_status_question_gets_that_group_and_nothing_else(
    tmp_path: Path, asked: str, cases: list[int]
) -> None:
    assert sorted(v for _, v in _cases(tmp_path, TB, asked)) == cases


def test_a_birth_status_count_is_never_divided_by_the_whole_population(tmp_path: Path) -> None:
    engine, _ = built(tmp_path, TB)
    out = analysis.get_rate(
        registry(), engine, condition="foreign-born tuberculosis", year=2023, locations=["Michigan"],
        source_id=TB, fmt="json",
    )  # fmt: skip
    assert isinstance(out, dict), out
    rows = [dict(zip(out.get("columns", []), r, strict=True)) for r in out.get("rows", [])]
    assert all(r.get("estimate") is None for r in rows), out


def test_a_not_available_row_keeps_its_count_and_a_zero_there_is_warned_of(tmp_path: Path) -> None:
    engine, manifest = built(tmp_path, TB)
    assert manifest.quality is not None and manifest.quality["rule_errors"] == []
    got = {str(r["test"]): str(r["status"]) for r in manifest.quality["results"]}
    assert got.pop("zero_marked_not_available") == "warn"
    assert set(got.values()) == {"pass"}, got
    out = tools.query_sql(
        engine,
        sql=f"SELECT cases, rate FROM {TB} WHERE suppression = 'Data not available' ORDER BY cases",
        fmt="json",
    )
    assert isinstance(out, dict) and [r[0] for r in out["rows"]] == [0, 12, 64, 96], out


@pytest.mark.parametrize("asked", ["hepatitis A", "viral hepatitis"])
def test_hepatitis_a_is_among_what_its_plain_names_reach(tmp_path: Path, asked: str) -> None:
    assert (2022, 60) in _cases(tmp_path, HEP, asked)


@pytest.mark.parametrize("asked", ["chronic hepatitis C", "chronic hepatitis B", "perinatal hepatitis B"])
def test_a_chronic_or_perinatal_question_is_not_answered_with_acute_counts(
    tmp_path: Path, asked: str
) -> None:
    engine, _ = built(tmp_path, HEP)
    out = tools.get_series(
        registry(),
        engine,
        condition=asked,
        locations=["Michigan"],
        source_id=HEP,
        measure="cases",
        fmt="json",
    )
    assert isinstance(out, dict) and not out.get("rows"), out


def test_a_question_asking_both_acute_and_chronic_keeps_both() -> None:
    found = tools.series_for(registry(), "acute and chronic hepatitis B")
    conditions = {s.condition.lower() for _, s in found}
    assert any("chronic" in c for c in conditions) and any("acute" in c for c in conditions), conditions
