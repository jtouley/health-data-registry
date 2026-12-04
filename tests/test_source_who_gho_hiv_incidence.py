"""who_gho_hiv_incidence (WHO GHO SDGHIV, new HIV infections per 1000 uninfected population) through the real catalog.

WHO's terms forbid keeping a copy, so the source is read live: here a fake publisher answers in memory with
synthetic OData rows (made-up numbers, WHO's field names and codes), and nothing is written to disk.
"""

from __future__ import annotations

import csv
import io
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb
import pytest

from health_data_registry import tools, transform_gen
from health_data_registry.live import load_live
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, load_registry
from health_data_registry.staging import ContractLayoutRefused
from health_data_registry.store import RawFetch

ROOT = Path(__file__).resolve().parents[1]
DS = "who_gho_hiv_incidence"
URL = "https://ghoapi.azureedge.net/api/SDGHIV"


def _row(
    i: int,
    place: str,
    kind: str,
    year: int,
    sex: str,
    v: float,
    lo: float,
    hi: float,
    shown: str | None = None,
) -> dict[str, Any]:
    parent = None if kind != "COUNTRY" else "AFR"
    return {
        "Id": i, "IndicatorCode": "SDGHIV", "SpatialDimType": kind, "SpatialDim": place, "TimeDimType": "YEAR",
        "ParentLocationCode": parent, "ParentLocation": None if parent is None else "Africa", "Dim1Type": "SEX",
        "TimeDim": year, "Dim1": sex, "Dim2Type": None, "Dim2": None, "Dim3Type": None, "Dim3": None,
        "DataSourceDimType": None, "DataSourceDim": None, "Value": shown or f"{v} [{lo} - {hi}]", "NumericValue": v,
        "Low": lo, "High": hi, "Comments": None, "Date": "2026-07-31T13:20:25.203+02:00",
    }  # fmt: skip


ROWS = [
    _row(1, "ZAF", "COUNTRY", 2023, "SEX_BTSX", 4.0, 3.5, 4.6),
    _row(2, "ZAF", "COUNTRY", 2023, "SEX_FMLE", 5.0, 4.3, 5.8),
    _row(3, "ZAF", "COUNTRY", 2023, "SEX_MLE", 3.0, 2.5, 3.6),
    _row(4, "ZAF", "COUNTRY", 2024, "SEX_BTSX", 3.8, 3.2, 4.4),
    _row(5, "GLOBAL", "GLOBAL", 2024, "SEX_BTSX", 0.2, 0.15, 0.27),
]


def _get(rows: list[dict[str, Any]]) -> Any:
    def get(url: str) -> RawFetch:
        assert url.startswith(URL), url
        body = json.dumps({"@odata.context": "x", "value": rows}).encode()
        return RawFetch(
            url=url, content=body, sha256="0" * 64, retrieved_at=datetime(2026, 11, 25, tzinfo=UTC)
        )

    return get


@pytest.fixture
def live(tmp_path: Path) -> tuple[Registry, Engine, Path]:
    reg = load_registry(ROOT)
    lake = tmp_path / "lake"
    eng = Engine(registry=reg, lake=lake, hub=None, fetch_at_run_time=True, getter=_get(ROWS))
    return reg, eng, lake


def _table(out: Any) -> list[dict[str, Any]]:
    assert isinstance(out, dict), out
    return [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]


def test_read_live_never_stored_and_no_dbt_model() -> None:
    reg = load_registry(ROOT)
    ds = reg.get(DS)
    assert ds.entry.tier == "live" and not ds.entry.licence.redistribution and not ds.entry.hosted
    files = transform_gen.generate(reg)
    assert not any(DS in str(p) for p in files)
    assert DS not in transform_gen.raw_sources(reg)


def test_both_sexes_with_its_bounds_and_whos_terms_on_every_answer(
    live: tuple[Registry, Engine, Path],
) -> None:
    reg, eng, lake = live
    out = tools.get_series(reg, eng, condition="HIV", locations=["ZAF"], source_id=DS, fmt="json")
    rows = _table(out)
    assert [(r["year"], r["value"], r["lower"], r["upper"]) for r in rows] == [
        (2023, 4.0, 3.5, 4.6),
        (2024, 3.8, 3.2, 4.4),
    ]
    assert {r["measure"] for r in rows} == {"estimate"}
    notes = " ".join(out["notes"])
    assert "Terms and Conditions for datasets" in notes and "not stored" in notes
    assert not lake.exists() or not any(lake.rglob("*"))  # nothing written


def test_female_and_male_are_never_added_to_make_both_sexes(live: tuple[Registry, Engine, Path]) -> None:
    _, eng, _ = live
    out = eng.query_metric(
        DS, "hiv_incidence_rate_by_sex", filters={"place": ["ZAF"]}, group_by=["sex", "year"]
    )
    assert "sum(" not in out["sql"].lower()
    at = {c: i for i, c in enumerate(out["columns"])}
    got = sorted((r[at["sex"]], r[at["hiv_incidence_rate_by_sex"]]) for r in out["rows"])
    assert got == [("SEX_FMLE", 5.0), ("SEX_MLE", 3.0)]


def test_a_place_with_no_who_row_gets_nothing_rather_than_a_guess(
    live: tuple[Registry, Engine, Path],
) -> None:
    reg, eng, _ = live
    out = tools.get_series(reg, eng, condition="HIV", locations=["USA"], source_id=DS, fmt="json")
    assert isinstance(out, dict) and out.get("refused") == "filter_matched_nothing", out
    assert not out.get("rows")


def test_a_us_state_question_is_told_no() -> None:
    reg = load_registry(ROOT)
    text = tools.suggest_datasets(reg, "new HIV infections in Michigan")
    assert isinstance(text, str)
    rows = {r["source_id"]: r for r in csv.DictReader(x for x in io.StringIO(text) if not x.startswith("#"))}
    assert rows[DS]["can_answer"] == "no"
    assert "not state" in rows[DS]["why"]


def test_an_omitted_field_refuses_the_source_in_memory_only() -> None:
    """A publisher that stops sending a declared field refuses the source for the session; nothing is kept."""
    reg = load_registry(ROOT)
    con = duckdb.connect()
    good = load_live(
        con, reg.get(DS), [{k: (None if v is None else str(v)) for k, v in r.items()} for r in ROWS]
    )
    assert good.staging.row_count == len(ROWS)
    assert all(r["status"] == "pass" for r in good.quality.results), good.quality.results
    con.execute(f'DROP TABLE "{DS}"')
    with pytest.raises(ContractLayoutRefused):
        load_live(con, reg.get(DS), [{k: str(v) for k, v in r.items() if k != "Dim1"} for r in ROWS])


def test_an_estimate_outside_its_bounds_warns_and_is_shown_as_published() -> None:
    reg = load_registry(ROOT)
    con = duckdb.connect()
    bad = [*ROWS[:4], _row(9, "GLOBAL", "GLOBAL", 2024, "SEX_BTSX", 0.5, 0.15, 0.27)]
    got = load_live(
        con, reg.get(DS), [{k: (None if v is None else str(v)) for k, v in r.items()} for r in bad]
    )
    status = {r["test"]: r["status"] for r in got.quality.results}
    assert status["bounds_hold_the_estimate"] == "warn"
    assert status["rate_not_negative"] == "pass"


def test_the_both_sexes_series_keeps_whos_region_and_global_rows(live: tuple[Registry, Engine, Path]) -> None:
    """totalRows marks the region and GLOBAL rows; the metric reads them as published (exclude_total_rows: false)."""
    reg, eng, _ = live
    out = tools.get_series(reg, eng, condition="HIV", locations=["GLOBAL"], source_id=DS, fmt="json")
    assert [(r["location"], r["year"], r["value"], r["lower"], r["upper"]) for r in _table(out)] == [
        ("GLOBAL", 2024, 0.2, 0.15, 0.27)
    ]


def test_gbd_alignment_keeps_whos_bounds(live: tuple[Registry, Engine, Path]) -> None:
    reg, eng, _ = live
    out = tools.get_aligned_with_gbd(reg, eng, condition="HIV", locations=["ZAF"], fmt="json")
    rows = [r for r in _table(out) if r["source_id"] == DS]
    assert [(r["year"], r["observed_value"], r["lower"], r["upper"]) for r in rows] == [
        (2023, 4.0, 3.5, 4.6),
        (2024, 3.8, 3.2, 4.4),
    ]


def _statuses(rows: list[dict[str, Any]]) -> dict[str, str]:
    reg = load_registry(ROOT)
    got = load_live(
        duckdb.connect(),
        reg.get(DS),
        [{k: (None if v is None else str(v)) for k, v in r.items()} for r in rows],
    )
    assert not got.quality.rule_errors, got.quality.rule_errors
    return {str(r["test"]): str(r["status"]) for r in got.quality.results}


def _with(i: int, **changes: Any) -> dict[str, Any]:
    return {**_row(i, "ZAF", "COUNTRY", 2025, "SEX_BTSX", 3.6, 3.0, 4.2), **changes}


@pytest.mark.parametrize(
    ("bad", "rule", "status"),
    [
        (
            _row(9, "ZAF", "COUNTRY", 2024, "SEX_BTSX", 3.8, 3.2, 4.4),
            "one_row_per_place_year_and_sex",
            "fail",
        ),
        (_with(9, IndicatorCode="SDGHIV_X"), "indicator_is_sdghiv", "fail"),
        (_with(9, NumericValue=-1.0), "rate_not_negative", "fail"),
        (_with(9, Low=-0.1), "rate_not_negative", "fail"),
        (_with(9, High=-0.1, NumericValue=None, Low=None), "rate_not_negative", "fail"),
        (_with(9, Dim1=None), "every_row_has_a_sex", "fail"),
        (_with(9, Dim1="SEX_NOA"), "sex_is_one_the_series_read", "warn"),
        (_with(9, Low=4.5, High=4.0, NumericValue=None), "bounds_hold_the_estimate", "warn"),
        (_with(9, NumericValue=0.5, Low=0.15, High=0.27), "bounds_hold_the_estimate", "warn"),
    ],
)
def test_each_rule_fails_on_the_row_it_names(bad: dict[str, Any], rule: str, status: str) -> None:
    got = _statuses([*ROWS, bad])
    assert got[rule] == status, got
    assert _statuses(ROWS)[rule] == "pass"


def test_a_failed_check_reaches_the_series_answer(tmp_path: Path) -> None:
    """A live read serves the rows whatever a check says; the check's caveat must come with them."""
    reg = load_registry(ROOT)
    bad = [*ROWS[:3], _row(4, "ZAF", "COUNTRY", 2024, "SEX_BTSX", -1.0, 3.2, 4.4), ROWS[4]]
    eng = Engine(registry=reg, lake=tmp_path / "lake", hub=None, fetch_at_run_time=True, getter=_get(bad))
    out = tools.get_series(reg, eng, condition="HIV", locations=["ZAF"], source_id=DS, fmt="json")
    assert (2024, -1.0) in [(r["year"], r["value"]) for r in _table(out)]  # shown as WHO published it
    assert isinstance(out, dict)
    notes = " ".join(out["notes"])
    assert "A data check on this source failed" in notes and "never negative" in notes


def test_a_row_without_a_sex_is_kept_and_its_check_fails() -> None:
    """Show everything (ADR 0018): a row with no sex fails every_row_has_a_sex but is still loaded as WHO sent it."""
    reg = load_registry(ROOT)
    rows = [*ROWS, _with(9, Dim1=None)]
    got = load_live(
        duckdb.connect(),
        reg.get(DS),
        [{k: (None if v is None else str(v)) for k, v in r.items()} for r in rows],
    )
    assert got.staging.row_count == len(rows)
    assert {str(r["test"]): str(r["status"]) for r in got.quality.results}["every_row_has_a_sex"] == "fail"


# WHO's own display string for an estimate below its threshold (read from the GHO API on 2026-12-04): the numbers
# hold the cut-offs, and the '<' says each is below it.
CENSORED = _row(6, "BTN", "COUNTRY", 2024, "SEX_BTSX", 0.1, 0.01, 0.1, shown="<0.1 [<0.01 - <0.1]")


def _live_with(tmp_path: Path, rows: list[dict[str, Any]]) -> tuple[Registry, Engine]:
    reg = load_registry(ROOT)
    return reg, Engine(
        registry=reg, lake=tmp_path / "lake", hub=None, fetch_at_run_time=True, getter=_get(rows)
    )


def test_a_value_below_whos_threshold_keeps_its_mark_and_never_reads_as_the_estimate(tmp_path: Path) -> None:
    """'<0.1 [<0.01 - <0.1]' is never shown as 0.1 [0.01-0.1] without a word: the '<' marks the value and each
    bound, staging reads them from WHO's text, and the raw field stays as sent."""
    reg, eng = _live_with(tmp_path, [*ROWS, CENSORED])
    out = tools.get_series(reg, eng, condition="HIV", locations=["BTN"], source_id=DS, fmt="json")
    (row,) = _table(out)
    assert (row["value"], row["lower"], row["upper"], row["flag"]) == (0.1, 0.01, 0.1, "<")
    assert "WHO's display (estimate [low - high]): <0.1 [<0.01 - <0.1]" in row["details"]
    assert "lower bound mark: <" in row["details"] and "upper bound mark: <" in row["details"]
    assert isinstance(out, dict)
    notes = " ".join(out["notes"])
    assert "'<' = below the number shown" in notes and "the value is the cut-off, not the estimate" in notes
    assert "low_mark marks the bound in low" in notes
    # An estimate WHO shows itself carries no mark.
    plain = _table(tools.get_series(reg, eng, condition="HIV", locations=["ZAF"], source_id=DS, fmt="json"))
    assert {r["flag"] for r in plain} == {None}


def test_staging_reads_the_marks_and_keeps_the_raw_text() -> None:
    reg = load_registry(ROOT)
    con = duckdb.connect()
    load_live(
        con, reg.get(DS), [{k: (None if v is None else str(v)) for k, v in r.items()} for r in [CENSORED]]
    )
    got = con.execute(
        f'SELECT value_text, value_mark, low_mark, high_mark, numeric_value FROM "{DS}"'
    ).fetchall()
    assert got == [("<0.1 [<0.01 - <0.1]", "<", "<", "<", 0.1)]


def test_sex_is_read_by_whos_code_meanings_and_a_both_sexes_only_place_says_so(
    live: tuple[Registry, Engine, Path],
) -> None:
    reg, eng, _ = live
    out = tools.get_series(reg, eng, condition="HIV", locations=["ZAF", "GLOBAL"], sex="female", source_id=DS,
                           fmt="json")  # fmt: skip
    rows = _table(out)
    assert [(r["location"], r["year"], r["value"], r["breakdown"]) for r in rows] == [
        ("ZAF", 2023, 5.0, "sex: SEX_FMLE (female)")
    ]
    assert isinstance(out, dict)
    assert any("GLOBAL (published there only for sex: SEX_BTSX (both sexes))" in n for n in out["notes"])
    # Both sexes is WHO's own estimate and the default; male is its own row, never added to female.
    male = _table(tools.get_series(reg, eng, condition="HIV", locations=["ZAF"], sex="male", source_id=DS,
                                   fmt="json"))  # fmt: skip
    assert [(r["year"], r["value"]) for r in male] == [(2023, 3.0)]


def test_region_and_global_rows_say_they_are_who_aggregates(live: tuple[Registry, Engine, Path]) -> None:
    reg, eng, _ = live
    (row,) = _table(
        tools.get_series(reg, eng, condition="HIV", locations=["GLOBAL"], source_id=DS, fmt="json")
    )
    assert row["details"].startswith("WHO aggregate, not a country and not a sum")
    assert "WHO regions are not GBD regions" in row["details"]
    country = _table(tools.get_series(reg, eng, condition="HIV", locations=["ZAF"], source_id=DS, fmt="json"))
    assert not any("WHO aggregate" in r["details"] for r in country)
