"""MDHHS's retired flu dashboard files (mdhhs_flu_doses_2019_2021, mdhhs_flu_doses_2024_25,
mdhhs_flu_coverage_2024_25) through the real catalog and tools, read from a private store of made-up lines in the
files' layout (hard rule 5; the terms forbid copying)."""

from __future__ import annotations

from typing import Any

import pytest

from health_data_registry import tools
from health_data_registry.query import Engine
from tests.mdhhs_pdf_helpers import fixture_records, private_engine, quality_of

PAST, LAST, COVERAGE = "mdhhs_flu_doses_2019_2021", "mdhhs_flu_doses_2024_25", "mdhhs_flu_coverage_2024_25"


@pytest.fixture(scope="module")
def retired_files(tmp_path_factory: pytest.TempPathFactory) -> Engine:
    return private_engine(tmp_path_factory.mktemp("lake"), PAST, LAST, COVERAGE)


def _sql(eng: Engine, sql: str) -> list[tuple[Any, ...]]:
    answered = tools.query_sql(eng, sql, fmt="json")
    assert isinstance(answered, dict), answered
    return [tuple(row) for row in answered.get("rows", [])]


def test_a_cut_county_name_and_its_season_are_read_and_lines_add_up(retired_files: Engine) -> None:
    got = _sql(
        retired_files,
        f"SELECT season, county_printed, SUM(doses) FROM {PAST} WHERE county_printed IN ('Washte', 'Alcona', 'School') "
        "GROUP BY season, county_printed ORDER BY season, county_printed",
    )
    assert [r[:3] for r in got] == [
        ("2019-20", "Alcona", 3),
        ("2019-20", "School", 9),
        ("2020-21", "Washte", 7),
    ]
    named = _sql(retired_files, f"SELECT DISTINCT place FROM {PAST} WHERE county_printed = 'School'")
    assert named[0][0] == "Schoolcraft County, Michigan"


def test_the_last_seasons_lines_add_up_by_county_and_week(retired_files: Engine) -> None:
    got = _sql(
        retired_files,
        f"SELECT week_ending, SUM(doses) FROM {LAST} WHERE place = 'Washtenaw County, Michigan' GROUP BY week_ending ORDER BY 1",
    )
    assert [r[1] for r in got] == [7, 5]


def test_coverage_is_the_seasons_last_week_and_a_figure_over_100_says_so(retired_files: Engine) -> None:
    out = tools.get_series(
        retired_files.registry, retired_files, condition="influenza vaccination", locations=["Wayne County, Michigan"],
        source_id=COVERAGE, fmt="json",
    )  # fmt: skip
    assert isinstance(out, dict)
    assert "over 100%" in str(out)
    rows = [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]
    assert [r["value"] for r in rows] == [133.3]


@pytest.mark.parametrize("source", [PAST, LAST, COVERAGE])
def test_the_checks_run_and_pass_on_the_fixture_and_a_repeated_line_fails(
    retired_files: Engine, source: str
) -> None:
    records = fixture_records(source)
    good = quality_of(retired_files, source, records)
    assert not good.rule_errors and not good.never_ran
    assert [r["test"] for r in good.results if r.get("status") != "pass"] == []
    failed = {
        r["test"]
        for r in quality_of(retired_files, source, [*records, records[0]]).results
        if r.get("status") != "pass"
    }
    assert any("one_row_per_file_line" in t for t in failed)
