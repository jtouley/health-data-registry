"""A publisher's mark beside a figure is explained on the rows that carry it, and the flag-codes note names only the
codes an answer shows (hard rules 1 and 2). Made-up rows."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from health_data_registry import analysis, tools
from health_data_registry.query import Engine, said_marks
from health_data_registry.registry import Marks, RegistryError, _check_marks
from tests.fixture_lake_helpers import built, registry

VAX = "cdc_schoolvaxview_kindergarten"
LESS = "'<' = fewer than 0.1% of kindergartners had the exemption (CDC's footnote on exemption rows)"


def _row(year: str, estimate: str, mark: str) -> dict[str, Any]:
    return {
        "vaccine": "Exemption", "dose": "Medical Exemption", "geography_type": "States", "geography": "Michigan",
        "year_season": year, "coverage_estimate": estimate, "survey_type": "Census", "foot_notes": mark,
    }  # fmt: skip


@pytest.fixture
def engine(tmp_path: Path) -> Engine:
    rows = [_row("2021-22", "0.3", "†"), _row("2022-23", "0.2", "*"), _row("2023-24", "0.1", "<. †")]
    return built(tmp_path, VAX, rows)[0]


def _series(engine: Engine, **ask: Any) -> tuple[dict[str, str], list[str]]:
    out = tools.get_series(
        engine.registry,
        engine,
        condition="Exemption",
        source_id=VAX,
        locations=["Michigan"],
        fmt="json",
        **ask,
    )
    assert isinstance(out, dict)
    at = {c: i for i, c in enumerate(out["columns"])}
    status = {
        str(r[at["year"]]): str(r[at["period_status"]])
        for r in out["rows"]
        if "medical" in r[at["condition"]] and "non-medical" not in r[at["condition"]].lower()
    }
    return status, [str(n) for n in out["notes"]]


def test_a_marked_row_says_what_its_mark_means_and_no_note_calls_cdcs_other_symbols_unknown(
    engine: Engine,
) -> None:
    status, notes = _series(engine)
    assert LESS in status["2023-24"]
    assert "'<'" not in status["2021-22"] and "'<'" not in status["2022-23"]
    said = " ".join(notes)
    assert "doesn't list" not in said and "reason for an empty value:" not in said


def test_the_mark_is_said_in_the_rate_and_comparison_flags(engine: Engine) -> None:
    out = analysis.compare_rates(
        engine.registry, engine, condition="Exemption", location="Michigan", year=2023, other_year=2022,
        source_id=VAX,
    )  # fmt: skip
    marked = [line for line in str(out).splitlines() if line.startswith("Michigan 2023-24,")]
    unmarked = [line for line in str(out).splitlines() if line.startswith("Michigan 2022-23,")]
    assert marked and all(LESS in line for line in marked)
    assert unmarked and not any("'<'" in line for line in unmarked)


def test_describe_dataset_lists_the_mark() -> None:
    assert f"foot_notes marks: {LESS}" in str(tools.describe_dataset(registry(), VAX))


@pytest.mark.parametrize(
    ("cell", "said"), [("<", LESS), ("<.†.‡", LESS), (">=. *", ""), ("", ""), (None, "")]
)
def test_a_mark_is_read_from_a_cell_that_joins_several(cell: str | None, said: str) -> None:
    assert said_marks(registry().get(VAX), cell) == said


# ------------------------------------------------------------- the flag-codes note names only the codes shown


def _nndss(week: int, count: str | None, flag: str | None) -> dict[str, Any]:
    row = {
        "states": "MICHIGAN", "year": "2024", "week": str(week), "label": "Legionellosis",
        "location1": "MICHIGAN", "sort_order": f"2024{week:02d}",
    }  # fmt: skip
    row |= {} if count is None else {"m3": count}
    return row | ({} if flag is None else {"m3_flag": flag})


def _code_note(tmp_path: Path, *rows: dict[str, Any]) -> str:
    # Another area's row with every flag column filled, so each of the contract's flag checks has values to judge.
    other = _nndss(52, None, "U") | {
        "states": "OHIO",
        "location1": "OHIO",
        "m1_flag": "-",
        "m2_flag": "-",
        "m4_flag": "-",
    }
    engine, _ = built(tmp_path, "cdc_nndss_weekly", [*rows, other])
    out = tools.get_series(
        engine.registry, engine, condition="Legionellosis", source_id="cdc_nndss_weekly",
        locations=["Michigan"], fmt="json",
    )  # fmt: skip
    assert isinstance(out, dict) and out["rows"]
    return " ".join(
        str(n) for n in out["notes"] if "'-' =" in str(n) or "'N' =" in str(n) or "'U' =" in str(n)
    )


def test_the_codes_note_names_only_the_codes_in_the_rows(tmp_path: Path) -> None:
    note = _code_note(tmp_path, _nndss(52, None, "N"))
    assert "'N' =" in note and "'U' =" not in note and "'-' =" not in note


def test_an_answer_whose_rows_show_no_code_has_no_codes_note(tmp_path: Path) -> None:
    assert _code_note(tmp_path, _nndss(52, "5", None)) == ""


def test_a_trend_that_fits_a_marked_figure_says_so(engine: Engine) -> None:
    out = analysis.get_trend(
        engine.registry, engine, condition="Exemption", location="Michigan", year_start=2021, year_end=2023,
        source_id=VAX,
    )  # fmt: skip
    assert f"the trend fits figures marked {LESS} (2023-24)." in str(out)


@pytest.mark.parametrize(
    "marks",
    [
        {"column": "no_such_column", "meanings": {"<": "x"}},
        {"column": "survey_type", "meanings": {"<": "x"}},
        {"column": "foot_notes", "meanings": {"< .": "x"}},
    ],
)
def test_marks_that_the_column_cannot_hold_fail_to_load(marks: dict[str, Any]) -> None:
    ds = registry().get(VAX)
    measure = ds.semantic.measure("percent_of_kindergartners")
    bad = measure.model_copy(update={"marks": Marks(**marks, source="https://data.cdc.gov/x")})
    with pytest.raises(RegistryError, match="marks|mark "):
        _check_marks(VAX, ds.contract, bad)
