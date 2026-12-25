"""A published series whose periods carry the publisher's footnote mark ('2023–24***'): each is read as its period,
keeps its printed label and says what the mark means. Synthetic values only."""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import analysis, published
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, load_registry
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import CATALOG, CONTRACT, SEMANTIC, raw_fetch, write_registry

MARKS = {"*": "one star", "***": "three stars", "*†": "star and dagger"}
SEASONS = {"2008–09*†": "1.0", "2021–22": "2.0", "2022–23": "3.0", "2023–24***": "4.0"}
YEAR = """\
      - name: year
        physicalType: INTEGER
        logicalType: integer
        required: true
        description: MMWR year of report.
        customProperties: [{property: role, value: dimension}]
"""
SEASON = f"""\
      - name: year
        physicalType: VARCHAR
        logicalType: string
        required: true
        description: The season as printed, footnote mark included.
        customProperties:
          - {{property: role, value: dimension}}
          - {{property: periodMarks, value: {MARKS!r}}}
"""
RECORDS = [
    {"states": "MICHIGAN", "year": season, "label": "Legionellosis", "m1": "1", "m2": rate}
    for season, rate in SEASONS.items()
]
ASK: dict[str, Any] = {"condition": "Legionellosis", "fmt": "json"}


def _said(mark: str) -> str:
    return f"'{mark}' = {MARKS[mark]} (the publisher's footnote)"


def _rows(out: Any) -> list[dict[str, Any]]:
    assert not isinstance(out, str) and not isinstance(out, dict), out
    return [dict(zip(out.columns, r, strict=True)) for r in out.rows]


@pytest.fixture(scope="module")
def seasons(tmp_path_factory: pytest.TempPathFactory) -> tuple[Registry, Engine]:
    tmp = tmp_path_factory.mktemp("marked")
    assert YEAR in CONTRACT
    semantic = SEMANTIC.replace(
        "type: time, non_additive: false", "type: time, grain: season, non_additive: false"
    )
    root = write_registry(
        tmp / "reg", catalog=CATALOG, contract=CONTRACT.replace(YEAR, SEASON), semantic=semantic
    )
    reg = load_registry(root)
    (tmp / "lake").mkdir()
    f = tmp / "p.ndjson"
    write_ndjson(f, RECORDS)
    url = "https://data.cdc.gov/resource/toy0-toy0.json"
    build_snapshot(tmp / "lake", reg.get("toy_cases"), [raw_fetch(url, RECORDS)], [f])
    return reg, Engine(registry=reg, lake=tmp / "lake", hub=None, fetch_at_run_time=False)


def _trend(reg: Registry, eng: Engine) -> Any:
    return published.get_trend(
        reg,
        eng,
        location="Michigan",
        year_start=None,
        year_end=None,
        weeks=None,
        include_provisional=False,
        **ASK,
    )


def test_a_marked_season_is_fitted_under_its_printed_label(seasons: tuple[Registry, Engine]) -> None:
    out = _trend(*seasons)
    (row,) = _rows(out)
    for season, mark in (("2023–24***", "***"), ("2008–09*†", "*†")):
        (note,) = [n for n in out.notes if f"the trend includes {season}, where" in n]
        assert _said(mark) in note
    assert (row["period"], row["points_used"], row["left_out"]) == ("2008–09*† to 2023–24***", 4, "")


def test_get_rate_reads_a_marked_season_and_says_what_its_mark_means(
    seasons: tuple[Registry, Engine],
) -> None:
    reg, eng = seasons
    for year, season, mark in ((2023, "2023–24***", "***"), (2008, "2008–09*†", "*†")):
        (row,) = _rows(published.get_rate(reg, eng, year=year, locations=["Michigan"], **ASK))
        assert (row["period"], row["period_status"], row["flags"]) == (season, _said(mark), "")


def test_compare_rates_sets_two_marked_seasons_side_by_side(seasons: tuple[Registry, Engine]) -> None:
    reg, eng = seasons
    out = published.compare_rates(
        reg, eng, location="Michigan", year=2023, other_year=2008, other_location=None, week=None, **ASK
    )
    rows = _rows(out)
    assert [(r["what"], r["flags"]) for r in rows[:2]] == [
        ("Michigan 2023–24***", _said("***")),
        ("Michigan 2008–09*†", _said("*†")),
    ]
    assert rows[2]["estimate"] == 4.0  # the ratio 4.0 / 1.0, as for two unmarked seasons


def test_check_signal_still_says_a_season_series_is_not_weekly(seasons: tuple[Registry, Engine]) -> None:
    reg, eng = seasons
    (row,) = _rows(published.check_signal(reg, eng, location="Michigan", year=2023, week=30, **ASK))
    assert row["signal"].startswith("not checked: this series is not published weekly")


def test_the_count_path_reads_no_season_marked_or_not(seasons: tuple[Registry, Engine]) -> None:
    """There is no count answer to differ from: a season label is no calendar year to the count analyses."""
    reg, eng = seasons
    out = analysis.get_trend(reg, eng, location="Michigan", fit_on="counts", **ASK)
    assert isinstance(out, dict), (
        out
    )  # the publisher's own answer, with the count analysis' decline as a note
    assert any("no yearly rate or trend can be worked out" in n for n in out["notes"]), out["notes"]


# ------------------------------------------------------------------- cdc_sti_annual's '2024*', as its contract marks it

STI = "cdc_sti_annual"
FOOTNOTE = "'*' = 2024 data are provisional as of August 14, 2025. (the publisher's footnote)"
NATION = "the United States (50 states and DC, CDC's national figure)"
NOT_OVER = "provisional: the year had not ended when this figure was fetched"
CHLAMYDIA: dict[str, Any] = {"condition": "Chlamydia", "source_id": STI, "fmt": "json"}


def _sti(tmp: Path, fetched: datetime) -> tuple[Registry, Engine]:
    """Two years of CDC's Chlamydia case counts and its own total rate, in the table's own field names."""
    reg = load_registry(Path(__file__).resolve().parents[1])
    url = reg.get(STI).entry.source.api_url
    records = [
        {"STI": "Chlamydia", "Year": year, "document_url": url, "document_sha256": "0" * 64,
         "document_retrieved_at": fetched.isoformat(), "data_file": f"Public Spreadsheets/{member}.xlsx", **figure}
        for year, cases, rate in (("2023", "1000", "450.0"), ("2024*", "900", "440.0"))
        for member, figure in (
            ("STI - Cases by Year (US 2015-2024)", {"Cases": cases}),
            ("CT - Rates by Sex (US 2015-2024)", {"Sex": "Total", "Rate": rate}),
        )
    ]  # fmt: skip
    (tmp / "lake").mkdir()
    f = tmp / "p.ndjson"
    write_ndjson(f, records)
    fetch = dataclasses.replace(raw_fetch(url, records), retrieved_at=fetched)
    build_snapshot(tmp / "lake", reg.get(STI), [fetch], [f])
    return reg, Engine(registry=reg, lake=tmp / "lake", hub=None, fetch_at_run_time=False)


def _sti_trends(reg: Registry, eng: Engine) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """CDC's own rate trend (its one row) and the count trend's rows."""
    ask = {**CHLAMYDIA, "location": "United States"}
    rate = published.get_trend(
        reg, eng, year_start=None, year_end=None, weeks=None, include_provisional=True, **ask
    )
    counted = analysis.get_trend(reg, eng, fit_on="counts", **ask)
    assert not isinstance(rate, str | dict) and isinstance(counted, dict), (rate, counted)
    (row,) = _rows(rate)
    return row, [dict(zip(counted["columns"], r, strict=True)) for r in counted["rows"]]


def test_cdcs_marked_year_is_fitted_and_compared_as_the_count_path_does(tmp_path: Path) -> None:
    reg, eng = _sti(tmp_path, datetime(2026, 12, 5, tzinfo=UTC))
    rate = published.get_trend(
        reg, eng, location="United States", year_start=None, year_end=None, weeks=None,
        include_provisional=False, **CHLAMYDIA,
    )  # fmt: skip
    (row,) = _rows(rate)
    assert (row["period"], row["points_used"], row["left_out"]) == ("2023 to 2024*", 2, "")
    out = published.compare_rates(
        reg, eng, location="United States", year=2024, other_year=2023, other_location=None, week=None,
        **CHLAMYDIA,
    )  # fmt: skip
    assert [(r["what"], r["flags"]) for r in _rows(out)[:2]] == [
        (f"{NATION} 2024*", FOOTNOTE),
        (f"{NATION} 2023", ""),
    ]


def test_a_marked_year_not_over_when_fetched_is_left_out_of_both_trends(tmp_path: Path) -> None:
    """A copy fetched during 2024: neither the count trend nor CDC's own rate trend fits 2024 as a whole year."""
    reg, eng = _sti(tmp_path, datetime(2024, 6, 1, tzinfo=UTC))
    rate, counted = _sti_trends(reg, eng)
    assert rate["points_used"] == 1
    assert rate["left_out"].startswith(f"2024*: {NOT_OVER}")
    assert any(NOT_OVER in r["left_out"] for r in counted), counted
