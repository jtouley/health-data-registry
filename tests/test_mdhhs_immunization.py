"""MDHHS's immunization report cards and school files, from made-up workbooks to the answers."""

from __future__ import annotations

import functools
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import analysis, ingest, private, private_fill, tools
from health_data_registry.adapters.errors import LayoutError
from health_data_registry.adapters.https_file import read_records
from health_data_registry.history import unchanged
from health_data_registry.landing import ingestion
from health_data_registry.query import Engine
from health_data_registry.registry import load_registry
from tests.mdhhs_immunization_helpers import (
    CARDS,
    ROOT,
    SCHOOLS,
    Cells,
    all_counties,
    fill,
    filled,
    getter,
    school_row,
    site,
    table,
    workbook,
)


def _rows(engine: object, sql: str) -> list[list[object]]:
    out = tools.query_sql(engine, sql, fmt="json")  # type: ignore[arg-type]
    assert isinstance(out, dict), out
    return out["rows"]


def _series(engine: object, condition: str, place: str, source: str) -> str:
    return str(
        tools.get_series(
            engine.registry,  # type: ignore[attr-defined]
            engine,  # type: ignore[arg-type]
            condition=condition,
            locations=[place],
            source_id=source,
        )
    )


@pytest.fixture(autouse=True)
def _no_hub(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HDR_HUB", "off")


def test_each_cell_is_read_with_the_labels_around_it(tmp_path: Path) -> None:
    engine = filled(tmp_path)
    got = _rows(
        engine,
        f"SELECT report, statistic, value, denominator, CAST(period_date AS VARCHAR) FROM {CARDS} "
        "WHERE place = 'Bay' AND measure = '1+ MMR' AND statistic IS NOT NULL ORDER BY report, statistic",
    )
    assert ["county report card", "percent", 80.0, "people in MCIR", "2026-03-05"] in got
    assert ["county report card", "US average as printed", 90.1, "people in MCIR", "2026-03-05"] in got
    assert ["all counties workbook", "percent", 80.0, None, None] in got  # the workbook states no denominator


def test_a_question_about_a_county_or_the_state_is_answered_with_its_date(tmp_path: Path) -> None:
    engine = filled(tmp_path)
    for place, figure in (("Bay County", "80.0"), ("Michigan", "70.0")):
        answer = _series(engine, "MMR vaccination", place, CARDS)
        assert f"2026-03-05,{figure}" in answer, answer
    assert "61.0" not in _series(engine, "4313314 vaccination series", "Michigan", CARDS)


def test_a_county_card_that_differs_from_the_workbook_is_said_and_still_answered(tmp_path: Path) -> None:
    answer = _series(filled(tmp_path, card_mmr=81.0), "MMR vaccination", "Bay", CARDS)
    assert "81.0" in answer
    assert "a value differs from how it is usually published" in answer
    assert "a value differs" not in _series(filled(tmp_path / "same"), "MMR vaccination", "Bay", CARDS)


def test_schools_are_listed_by_county_and_a_county_the_file_lacks_is_said(tmp_path: Path) -> None:
    engine = filled(tmp_path)
    assert _rows(engine, f"SELECT grade, school_year, county FROM {SCHOOLS} ORDER BY county") == [
        ["Kindergarten", 2025, "Bay"],
        ["Kindergarten", 2025, "Gd. Traverse"],  # as sent; answers name the county Grand Traverse
    ]
    assert "Grand Traverse,2025,5.0" in _series(engine, "School waivers", "Grand Traverse County", SCHOOLS)
    assert "no rows for Keweenaw County" in _series(engine, "School waivers", "Keweenaw County", SCHOOLS)


def test_a_county_whose_report_card_cannot_be_read_is_named(tmp_path: Path) -> None:
    engine = filled(tmp_path, unreadable="Keweenaw")
    assert "report files has no figures from these: Keweenaw." in _series(
        engine, "MMR vaccination", "Bay County", CARDS
    )
    refused = _series(engine, "MMR vaccination", "Keweenaw County", CARDS)
    assert "report file for Keweenaw was not read into this copy" in refused, refused


def test_the_report_cards_are_read_in_batches_over_days(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The batched fill (ingest.py): files are asked for a few a day, held, and stored as one read once all are."""
    reg = load_registry(ROOT)
    ds = reg.get(CARDS)
    assert ingest.kind_of(ds) == "fill" and CARDS in ingest.jobs(reg, "fill", scheduled=True)
    assert ds.entry.source.fetching.version_params == ["rev"]
    object.__setattr__(ds.entry.source.fetching, "files_per_run", 2)  # this test's own registry
    pages = site()
    asked: list[str] = []
    fetch = getter(pages)

    def get(url: str, *args: Any, **kwargs: Any) -> Any:
        asked.append(url.rsplit("/", 1)[-1])
        return fetch(url)

    monkeypatch.setattr(private_fill, "fill", functools.partial(private_fill.fill, sleep=lambda _s: None))
    today = [datetime.now(UTC)]

    class Day:
        now = staticmethod(lambda tz=None: today[0])
        fromisoformat = staticmethod(datetime.fromisoformat)

    monkeypatch.setattr(ingest, "datetime", Day)
    found = ingestion(ROOT)
    assert found is not None
    stored = []
    for number in (1, 2):
        monkeypatch.setenv("GITHUB_RUN_ID", str(number))
        today[0] += timedelta(days=1)
        asked.clear()
        job = ingest.Job(reg, tmp_path, ds, found.crawl, scheduled=True, get=get)
        assert ingest.ingest(job, api=None) == 0
        stored.append((private.partitions(tmp_path, ds), [n.split("?")[0] for n in asked if ".xlsx" in n]))
    (first, one), (second, two) = stored
    assert not first and one == ["all.xlsx", "state.xlsx"]  # nothing half read is stored
    assert second and two == ["Bay.xlsx"]  # the held files are not asked for again


def test_a_reread_that_differs_only_in_when_it_was_fetched_is_the_same_read() -> None:
    before = [{"value": "1", "document_retrieved_at": "2026-01-01T00:00:00+00:00"}]
    after = [{"value": "1", "document_retrieved_at": "2026-02-01T00:00:00+00:00"}]
    assert unchanged(before, after)
    assert not unchanged(before, [{**after[0], "value": "2"}])


def _card_mmr(engine: object) -> list[list[object]]:
    return _rows(
        engine,
        f"SELECT CAST(period_date AS VARCHAR), value FROM {CARDS} WHERE report = 'county report card' "
        "AND measure = '1+ MMR' AND statistic = 'percent' ORDER BY 1",
    )


def test_a_reissued_file_replaces_the_one_before_and_a_new_date_is_kept_beside_it(tmp_path: Path) -> None:
    filled(tmp_path)
    assert _card_mmr(filled(tmp_path, day=9, card_mmr=81.0)) == [["2026-03-05", 81.0]]
    later = filled(tmp_path, day=10, card_mmr=82.0, as_of="June 5, 2026")
    assert _card_mmr(later) == [["2026-03-05", 81.0], ["2026-06-05", 82.0]]


def test_schools_of_one_name_both_stay_and_the_answer_says_so(tmp_path: Path) -> None:
    twins = [school_row("Twin School", "Bay", 5), school_row("Twin School", "Bay", 7.5)]
    answer = _series(filled(tmp_path, schools=twins), "School waivers", "Bay County", SCHOOLS)
    assert "Bay,2025,5.0" in answer and "Bay,2025,7.5" in answer, answer
    assert "does not say what tells them apart" in answer
    reissued = filled(tmp_path, day=9, schools=[school_row("Twin School", "Bay", 6), twins[1]])
    assert _rows(reissued, f"SELECT percent_waiver_total FROM {SCHOOLS} ORDER BY 1") == [[6.0], [7.5]]
    alone = _series(filled(tmp_path / "one"), "School waivers", "Bay County", SCHOOLS)
    assert "does not say what tells them apart" not in alone


def test_the_workbooks_column_names_are_never_a_countys_figure(tmp_path: Path) -> None:
    engine = filled(tmp_path)
    assert not _rows(
        engine,
        f"SELECT sheet_column FROM {CARDS} WHERE report = 'all counties workbook' AND sheet_row = '1' "
        "AND (place IS NOT NULL OR measure IS NOT NULL OR statistic IS NOT NULL)",
    )
    # Bay is the first county under the header row
    assert _rows(
        engine,
        f"SELECT sheet_row, value FROM {CARDS} WHERE place = 'Bay' AND report = 'all counties workbook' "
        "AND measure = 'Schools: percent waived, kindergarten' AND statistic = 'percent'",
    ) == [["2", 4.5]]


_HELD_OR_UNREAD = (
    "1 linked file(s) couldn't be read as declared or were held back by the person-level row check; the others "
    "were read."
)


@pytest.mark.parametrize(
    ("dataset", "kw"),
    [
        (CARDS, {"card_extra": {"A60": "Patient Name", "B60": "Age", "A61": "x", "B61": 4}}),
        (SCHOOLS, {"school_extra": "Date of Birth"}),
    ],
)
def test_the_person_level_check_reads_what_the_file_holds(
    tmp_path: Path, dataset: str, kw: dict[str, Any]
) -> None:
    """A cell sheet and a column no contract names are checked before they are reshaped or dropped. The file that
    trips the check is held back; where it was the only file, nothing is stored."""
    summary = fill(tmp_path, dataset, getter(site(**kw)))
    said = " ".join(summary.warnings)
    assert "person-level row check" in said
    assert "Patient" not in said and "Birth" not in said  # this job's log is public
    if dataset == SCHOOLS:
        assert not summary.written
    else:  # the county card is held; the workbook and the state card are served
        assert not _card_mmr(Engine(load_registry(ROOT), tmp_path))
        assert "not read" not in said and summary.written


def test_the_public_log_counts_a_file_that_cannot_be_read_and_quotes_nothing(tmp_path: Path) -> None:
    summary = fill(tmp_path, CARDS, getter(site(unreadable="Keweenaw")))
    assert summary.written
    assert summary.warnings == [_HELD_OR_UNREAD]


@pytest.mark.parametrize(
    ("cap", "value"), [("max_sheets", 1), ("max_rows", 5), ("max_uncompressed_bytes", 900)]
)
def test_a_workbook_is_capped_over_all_its_sheets(cap: str, value: int) -> None:
    reg = load_registry(ROOT)
    cfg = reg.datasets[CARDS].entry.source.config()
    with pytest.raises(LayoutError):
        read_records(reg.datasets[CARDS].entry, cfg.model_copy(update={cap: value}), all_counties(80.0))


# The data review's cases for a file that prints no date: the row is dated the day it was read, and says so.
WAIVERS = "which prints no date: the date shown is the day it was read"


def _asked(engine: Engine, tool: Any, **more: Any) -> str:
    return str(tool(engine.registry, engine, condition="School waivers", source_id=CARDS, **more))


def test_an_undated_workbook_is_dated_the_day_it_was_read_and_says_so(tmp_path: Path) -> None:
    engine = filled(tmp_path)
    answer = _asked(engine, tools.get_series, locations=["Bay County"])
    assert "Bay," in answer and ",4.5," in answer and WAIVERS in answer, answer
    for year in (2019, 2030):  # no year we didn't read it: nothing is given for it without saying so
        asked = _asked(engine, tools.get_series, locations=["Bay County"], year_start=year, year_end=year)
        assert ",4.5," not in asked or "NOT EXACTLY WHAT WAS ASKED" in asked, asked
        rate = _asked(engine, analysis.get_rate, locations=["Bay County"], year=year)
        assert ",4.5," not in rate or "NOT EXACTLY WHAT WAS ASKED" in rate, rate


def _with_sheets(sheets: dict[str, Cells]) -> dict[str, bytes]:
    pages = site()
    (url,) = [u for u in pages if u.endswith("all.xlsx?rev=1")]
    pages[url] = all_counties(80.0, sheets)
    return pages


_GRADES = table(
    [["cntyname", "waiv_K", "waiv_7", "waiv_O"], ["Bay", 4.5, 6.5, 8.5], ["Keweenaw", 50, 51, 52]]
)


def test_the_undated_waivers_still_compare_and_trend(tmp_path: Path) -> None:
    fill(tmp_path, CARDS, getter(_with_sheets({"Schools": _GRADES})))
    engine = Engine(load_registry(ROOT), tmp_path)
    read = int(str(_rows(engine, f"SELECT DISTINCT year(read_date) FROM {CARDS}")[0][0]))
    got = _asked(
        engine, analysis.compare_rates, location="Bay County", other_location="Keweenaw County", year=read
    )
    for bay, keweenaw in (("4.5", "50"), ("6.5", "51"), ("8.5", "52")):  # each grade's two figures
        assert bay in got and keweenaw in got, got
    assert "4.5" in _asked(engine, analysis.get_rate, locations=["Bay County"], year=read)
    trend = _asked(engine, analysis.get_trend, location="Bay County", year_start=2019, year_end=read)
    assert "None to None" not in trend and "None:" not in trend, trend


_BIRTH = table([["cntyname", "covgBirth", "Birth_Rank"], ["Bay", 80.5, 1], ["Alger", ".", "."]])


@pytest.mark.parametrize(("sheet", "held"), [("Child_Covg", False), ("Another_Sheet", True)])
def test_the_declared_birth_columns_are_read_on_their_own_sheet_only(
    tmp_path: Path, sheet: str, held: bool
) -> None:
    summary = fill(tmp_path, CARDS, getter(_with_sheets({sheet: _BIRTH})))
    assert ("person-level row check" in " ".join(summary.warnings)) is held, summary.warnings


_HEAD = ["cntyname", "covgBirth", "Birth_Rank"]
_ROWS: list[list[object]] = [["Bay", 80.5, 1], ["Alger", "<5", "*"]]


@pytest.mark.parametrize(
    "cells",
    [
        [_HEAD, *_ROWS, ["Keweenaw", "see note", 2]],  # a mark outside the list
        [["Made-up title", "for the sheet"], _HEAD, *_ROWS],
        [_HEAD, *_ROWS, ["A made-up note about these figures"]],
        [["cntyname", "covgBirth ", "Birth_Rank"], *_ROWS],
        [_HEAD, ["Bay", 80.5, 1, 45000]],  # a value under no header
    ],
)
def test_a_worksheet_that_is_not_as_declared_is_held_alone(tmp_path: Path, cells: list[list[object]]) -> None:
    summary = fill(tmp_path, CARDS, getter(_with_sheets({"Child_Covg": table(cells)})))
    assert "or worksheet(s)" in " ".join(summary.warnings), summary.warnings
    got = _rows(
        Engine(load_registry(ROOT), tmp_path),
        f"SELECT sheet_name, report FROM {CARDS} WHERE report <> 'state report card' GROUP BY ALL",
    )
    assert ["Schools", "all counties workbook"] in got and ["Bay", "county report card"] in got, got
    assert not [r for r in got if r[0] == "Child_Covg"], got


def test_a_declared_worksheet_keeps_its_usual_marks(tmp_path: Path) -> None:
    summary = fill(tmp_path, CARDS, getter(_with_sheets({"Child_Covg": table([_HEAD, *_ROWS])})))
    assert not summary.warnings, summary.warnings
    got = _rows(
        Engine(load_registry(ROOT), tmp_path),
        f"SELECT published_value FROM {CARDS} WHERE sheet_name = 'Child_Covg' AND published_value = '<5'",
    )
    assert got == [["<5"]]


def test_a_row_for_no_county_is_kept_and_is_not_a_place(tmp_path: Path) -> None:
    rows = table([["cntyname", "covgflupeds"], ["Newaygo", 4], ["No County Listed", "."]])
    fill(tmp_path, CARDS, getter(_with_sheets({"Flu_Covg": rows})))
    got = _rows(
        Engine(load_registry(ROOT), tmp_path),
        f"SELECT published_value, place FROM {CARDS} WHERE sheet_name = 'Flu_Covg' AND sheet_column = 'A' "
        "AND sheet_row <> '1' ORDER BY 1",
    )
    assert got == [["Newaygo", "Newaygo"], ["No County Listed", None]]


def test_every_row_of_the_teen_block_says_who_it_is_about(tmp_path: Path) -> None:
    pages = site()
    (url,) = [u for u in pages if u.endswith("state.xlsx?rev=1")]
    pages[url] = workbook(
        {
            "State Page 1": {
                "A1": "Michigan's Statewide Quarterly Immunization Report Card",
                "F3": "CURRENT DATA as of March 5, 2026",
                "A31": "2+ MenACWY (17yrs)",
                "B31": 41.5,
                "D31": "1+ Tdap",
                "E31": 71.5,
            }
        }
    )
    fill(tmp_path, CARDS, getter(pages))
    got = _rows(
        Engine(load_registry(ROOT), tmp_path),
        f"SELECT measure, population_group FROM {CARDS} WHERE report = 'state report card' "
        "AND statistic = 'percent' ORDER BY 1",
    )
    teens = "teens 13 through 17 years"
    assert got == [["1+ Tdap (teens)", teens], ["2+ MenACWY (17 years)", teens]]
