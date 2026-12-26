"""ahead_ehe_indicators (AHEAD's Ending the HIV Epidemic indicators, State totals sheet) through the real catalog.

Synthetic rows only (hard rule 5): the figures are made up; the sheet layout (a note on row 1, the header on row 2,
two blank rows and AHEAD's notes after the data), the column names and the labels are AHEAD's. The workbook is read
through the catalog's own https_file config, then stored and queried as the server does.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb
import pytest

from health_data_registry import analysis, tools
from health_data_registry.adapters import with_document
from health_data_registry.adapters.https_file import read_records
from health_data_registry.crawl import LiveOnly, refresh_dataset
from health_data_registry.live import LiveProvenance, load_live
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, load_registry
from health_data_registry.source_config import HttpsFileConfig
from health_data_registry.store import RawFetch
from tests.adapters.helpers import xlsx_bytes
from tests.csv_answer_helpers import rows_of as _csv

ROOT = Path(__file__).resolve().parents[1]
DS = "ahead_ehe_indicators"
URL = "https://ahead-files.hiv.gov/AHEAD_data_all_latest.xlsx"
# The provenance a live read's rows carry (live.live_provenance): a snapshot id and the raw sha256s.
PROV = LiveProvenance("live-20261211T120000Z-test", ("c" * 64,))
HEADER = [
    "state", "year", "indicator", "metric", "count", "count_lower_confidence_bound",
    "count_upper_confidence_bound", "rate_per_100000", "percentage", "percentage_lower_confidence_bound",
    "percentage_upper_confidence_bound", "relative_standard_error", "population", "population_description",
]  # fmt: skip
DX = ("Diagnoses", "New diagnoses", "Total persons alive")
INC = ("Incidence", "Estimated incidence", "Total persons alive")
VS = ("Viral suppression", "VL below 200 copies per milliliter", "Living diagnosed")
PREP = ("PrEP coverage", "Number prescribed PrEP", "Number with PrEP indications")


def _row(state: str, year: int, ind: tuple[str, str, str], **v: float | int) -> dict[str, Any]:
    r: dict[str, Any] = dict.fromkeys(HEADER)
    r.update(state=state, year=year, indicator=ind[0], metric=ind[1], population_description=ind[2])
    r.update({k: x for k, x in v.items()})
    return r


ROWS = [
    _row("Michigan", 2023, DX, count=700, rate_per_100000=8.2, population=8500000),
    _row("Puerto Rico", 2023, DX, count=300, rate_per_100000=10.7, population=2800000),
    _row(
        "Michigan",
        2023,
        INC,
        count=690,
        count_lower_confidence_bound=600,
        count_upper_confidence_bound=780,
        rate_per_100000=8.1,
        percentage_lower_confidence_bound=7.1,
        percentage_upper_confidence_bound=9.2,
        relative_standard_error=7.0,
        population=8500000,
    ),  # fmt: skip
    _row("Puerto Rico", 2023, INC, population=2800000),  # every figure empty (note IX.a)
    _row("Michigan", 2023, VS, count=12000, percentage=75.0, population=16000),
    _row("Michigan", 2024, VS, count=12500, percentage=76.0, population=16447),
    _row("Puerto Rico", 2023, VS),
    _row("Puerto Rico", 2024, VS, count=4000, percentage=80.0, population=5000),
    _row("Michigan", 2023, PREP, count=6000, percentage=20.0, population=30000),
    _row("Puerto Rico", 2023, PREP, count=1000, percentage=12.5, population=8000),
]


def _cell(v: Any) -> tuple[str, Any, int] | None:
    if v is None:
        return None
    return ("n", v, 0) if isinstance(v, int | float) else ("inlineStr", v, 0)


def _workbook(rows: list[dict[str, Any]], *, footer: int = 58) -> bytes:
    """AHEAD's layout: its preliminary-data note on row 1, the header on row 2, the data, then two blank rows and
    notes I to XIV, `footer` rows in all (58 on 2026-12-11)."""
    grid: list[list[tuple[str, Any, int] | None]] = [
        [("inlineStr", "Data for the years 2025 and 2026 are considered preliminary.", 0)]
    ]
    grid.append([("inlineStr", h, 0) for h in HEADER])
    grid += [[_cell(r[h]) for h in HEADER] for r in rows]
    blank: list[tuple[str, Any, int] | None] = [None]
    grid += [blank, blank]
    grid += [[("inlineStr", f"    {i}. A technical note.", 0)] for i in range(footer - 2)]
    return xlsx_bytes(grid, sheet="State totals")


def _records(body: bytes) -> tuple[list[dict[str, Any]], dict[str, str], RawFetch]:
    ds = load_registry(ROOT).get(DS)
    cfg = ds.entry.source.config()
    assert isinstance(cfg, HttpsFileConfig)
    fetch = RawFetch(URL, body, hashlib.sha256(body).hexdigest(), datetime(2026, 12, 11, 12, 0, tzinfo=UTC))
    _header, recs, provenance = read_records(ds.entry, cfg, body)
    return with_document(recs, fetch), provenance, fetch


def _get(body: bytes) -> Any:
    """A fake ahead-files.hiv.gov that serves `body` as the workbook."""

    def get(url: str) -> RawFetch:
        assert url == URL, url
        return RawFetch(
            url, body, hashlib.sha256(body).hexdigest(), datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
        )

    return get


def _store(tmp_path: Path, body: bytes) -> tuple[Registry, Engine, Path]:
    """The server's live read: the workbook fetched per question and its models run in memory, never stored."""
    reg = load_registry(ROOT)
    lake = tmp_path / "lake"
    return reg, Engine(registry=reg, lake=lake, hub=None, fetch_at_run_time=True, getter=_get(body)), lake


def _loaded(body: bytes) -> Any:
    """The live load of one workbook, in an in-memory DuckDB, as the server runs it."""
    records, _provenance, _fetch = _records(body)
    rows = [{k: (None if v is None else str(v)) for k, v in r.items()} for r in records]
    return load_live(duckdb.connect(), load_registry(ROOT).get(DS), rows, provenance=PROV)


def _statuses(body: bytes) -> dict[str, str]:
    got = _loaded(body)
    assert not got.quality.rule_errors, got.quality.rule_errors
    return {str(r["test"]): str(r["status"]) for r in got.quality.results}


@pytest.fixture
def real(tmp_path: Path) -> tuple[Registry, Engine, Path]:
    return _store(tmp_path, _workbook(ROWS))


def _table(out: Any) -> list[dict[str, Any]]:
    assert isinstance(out, dict), out
    return [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]


# ------------------------------------------------------------------------------------------------- catalog


def test_read_live_and_never_stored_until_a_maintainer_decides(tmp_path: Path) -> None:
    """AHEAD declares CC0, but its PrEP counts come from IQVIA, whose reuse terms aren't confirmed: read live per
    question, never stored or published, until a maintainer decides (hard rule 10; new sources stay private)."""
    ds = load_registry(ROOT).get(DS)
    assert ds.entry.tier == "live" and not ds.entry.licence.redistribution
    assert not ds.entry.hosted and ds.entry.hosting == "private"
    assert "IQVIA" in (ds.entry.licence.name or "")
    assert ds.entry.id_areas == ["hiv"] and ds.entry.conditions.labels == ["HIV"]
    assert {m.aggregation for m in ds.semantic.metrics} == {"none"}
    lake = tmp_path / "lake"
    with pytest.raises(LiveOnly, match="not refreshed into the public lake"):
        refresh_dataset(ds, lake, _get(_workbook(ROWS)), max_rows=200)
    assert not lake.exists() or not any(lake.rglob("*"))


def test_the_footer_and_the_header_row_come_from_the_catalog() -> None:
    records, provenance, _ = _records(_workbook(ROWS))
    assert len(records) == len(ROWS)
    assert provenance["skipped_footer_rows"] == "58"
    assert {r["state"] for r in records} == {"Michigan", "Puerto Rico"}
    assert not any(str(r["state"]).strip().endswith("technical note.") for r in records)


# ------------------------------------------------------------------------------------- the clinician's answer


def test_viral_suppression_and_prep_for_michigan_as_published(real: tuple[Registry, Engine, Path]) -> None:
    reg, eng, _ = real
    vs = tools.get_series(
        reg, eng, condition="HIV viral suppression", locations=["Michigan"], source_id=DS, fmt="json"
    )
    assert [(r["year"], r["value"]) for r in _table(vs)] == [(2023, 75.0), (2024, 76.0)]
    assert {r["measure"] for r in _table(vs)} == {"percent"}
    prep = tools.get_series(
        reg, eng, condition="PrEP coverage", locations=["Michigan"], source_id=DS, fmt="json"
    )
    assert [(r["year"], r["value"]) for r in _table(prep)] == [(2023, 20.0)]
    assert isinstance(prep, dict)
    notes = " ".join(prep["notes"])
    assert "IQVIA" in notes and "advises against citing" in notes
    assert "not clinic, Ryan White or other programme service data" in notes


def test_incidence_keeps_its_published_interval(real: tuple[Registry, Engine, Path]) -> None:
    reg, eng, _ = real
    out = tools.get_series(
        reg, eng, condition="estimated new HIV infections", locations=["Michigan"], source_id=DS, fmt="json"
    )
    assert [(r["year"], r["value"], r["lower"], r["upper"]) for r in _table(out)] == [
        (2023, 690.0, 600.0, 780.0)
    ]


def test_an_empty_cell_is_shown_as_unpublished_never_zero(real: tuple[Registry, Engine, Path]) -> None:
    reg, eng, _ = real
    out = tools.get_series(
        reg, eng, condition="HIV viral suppression", locations=["Puerto Rico"], source_id=DS, fmt="json"
    )
    rows = {r["year"]: r for r in _table(out)}
    assert rows[2024]["value"] == 80.0
    assert rows[2023]["value"] is None and rows[2023]["value"] != 0


def test_a_viral_suppression_question_in_michigan_finds_ahead() -> None:
    rows = {
        r["source_id"]: r
        for r in _csv(tools.suggest_datasets(load_registry(ROOT), "HIV viral suppression in Michigan"))
    }
    assert rows[DS]["can_answer"] in ("yes", "unknown"), rows[DS]


# ------------------------------------------------------------------------------- the footer guard, both ways


def test_a_longer_footer_leaves_a_blank_row_as_data_and_it_is_flagged(tmp_path: Path) -> None:
    """AHEAD's notes grow by one row: the catalog still skips 58, so a blank row before the notes is read as data,
    with no state. It is kept and flagged, so every answer says so."""
    notes = _loaded(_workbook(ROWS, footer=59)).notes()
    assert any("no usable value in state" in n for n in notes)


def test_a_shorter_footer_refuses_the_read_before_a_data_row_is_cut() -> None:
    """AHEAD's notes shrink by one row: the fixed footer would take the last data row, so the first row skipped is no
    longer blank and the read is refused (#599). The completeness rule still names a row missing from the data."""
    assert _statuses(_workbook(ROWS))["every_indicator_year_has_every_place"] == "pass"
    with pytest.raises(ValueError, match="first of the 58 footer rows"):  # a LayoutError
        _records(_workbook(ROWS, footer=57))
    assert _statuses(_workbook(ROWS[:-1]))["every_indicator_year_has_every_place"] == "fail"


# ------------------------------------------------------------------------- each contract rule, on its row


@pytest.mark.parametrize(
    ("change", "rule"),
    [
        ({2: {"count": 695}}, "incidence_rounded_to_ten"),
        ({4: {"percentage": 101.0}}, "percentage_in_range"),
        ({0: {"percentage": 5.0}}, "percentage_only_for_share_indicators"),
        ({0: {"count": None}, 1: {"count": None}}, "diagnoses_count_filled"),
        ({4: {"indicator": "Retention in care"}}, "indicator_is_one_of_the_six"),
        ({4: {"indicator": "Viral suppression "}}, "indicator_is_one_of_the_six"),
        ({4: {"metric": "VL below 200 copies/mL"}}, "counted_is_one_of_the_six"),
        ({2: {"relative_standard_error": 61.0}}, "nothing_shown_above_rse_50"),
    ],
)
def test_each_error_rule_fails_on_the_row_it_names(change: dict[int, dict[str, Any]], rule: str) -> None:
    assert _statuses(_workbook(ROWS))[rule] == "pass"
    rows = [{**r, **change.get(i, {})} for i, r in enumerate(ROWS)]
    assert _statuses(_workbook(rows))[rule] == "fail"


def test_one_empty_diagnoses_cell_is_kept_and_does_not_block_the_rest(tmp_path: Path) -> None:
    """Note IX.a: any cell can be empty. One empty diagnoses count is served as unpublished, never zero, and every
    other row still loads; the fill-rate rule blocks only a column empty in every Diagnoses row."""
    rows = [{**r, **({"count": None} if i == 1 else {})} for i, r in enumerate(ROWS)]
    reg, eng, _ = _store(tmp_path, _workbook(rows))
    out = tools.get_series(
        reg, eng, condition="HIV diagnoses", locations=["Puerto Rico"], source_id=DS, fmt="json"
    )
    assert [(r["year"], r["value"]) for r in _table(out)] == [(2023, None)]


def test_the_diagnoses_count_meets_the_real_census_population_aged_13_and_over(tmp_path: Path) -> None:
    """#817, the join on the real semantic models: AHEAD's state names key the same places as census_state_pop_age's,
    so Michigan's 2023 diagnoses find its Census population aged 13 and over (the denominator get_rate divides by);
    Puerto Rico, which that Census file doesn't hold, finds none and takes the whole population, with its flag."""
    from tests.source_census_state_pop_age_helpers import _load as load_census
    from tests.source_census_state_pop_age_helpers import expected

    lake = tmp_path / "lake"
    lake.mkdir()
    reg = load_census(ROOT, lake)
    eng = Engine(registry=reg, lake=lake, hub=None, fetch_at_run_time=True, getter=_get(_workbook(ROWS)))
    places = ["Michigan", "Puerto Rico"]
    counts = analysis.count_series(reg, "HIV", source_id=DS)
    assert [(s.label, s.ages and s.ages.words()) for _, s in counts] == [
        ("New HIV diagnoses, by state (AHEAD)", "people aged 13 and over")
    ]
    ds, s = counts[0]
    assert s.ages is not None
    got, _ = analysis.read_series(eng, ds, s, places, 2023, 2023)
    band = analysis._band_populations(reg, eng, counts, places, 2023, 2023)
    found = {o.place: analysis._band_denominator(band, s.ages, o.place, o.year) for o in got}
    mi = found["Michigan"]
    assert mi is not None and mi[0] == expected("26", 2023, 13, None) and mi[1].id == "census_state_pop_age"
    assert found["Puerto Rico"] is None


def _diagnoses_years() -> list[dict[str, Any]]:
    """Michigan and Puerto Rico diagnoses for 2017-2026: 2026 is half a year's count, so a trend that reads it as
    a full year looks like a decline."""
    rows: list[dict[str, Any]] = []
    for year in range(2017, 2026):
        rows.append(_row("Michigan", year, DX, count=700, rate_per_100000=8.2, population=8500000))
        rows.append(_row("Puerto Rico", year, DX, count=300, rate_per_100000=10.7, population=2800000))
    rows.append(_row("Michigan", 2026, DX, count=350, rate_per_100000=4.1, population=8500000))
    rows.append(_row("Puerto Rico", 2026, DX, count=150, rate_per_100000=5.3, population=2800000))
    return rows


def _with_workbook_hash(reg: Registry, body: bytes) -> None:
    """The notes statuses apply only when the file hash matches; a synthetic workbook is a different file."""
    import dataclasses

    sha = hashlib.sha256(body).hexdigest()
    ds = reg.get(DS)
    notes = ds.contract.period_statuses
    assert notes is not None
    updated = dataclasses.replace(ds.contract, period_statuses=dataclasses.replace(notes, raw_sha256=sha))
    datasets = reg.datasets
    assert isinstance(datasets, dict)
    datasets[DS] = dataclasses.replace(ds, contract=updated)


def test_a_part_year_from_the_notes_is_kept_and_qualified(tmp_path: Path) -> None:
    """#594: 2026 is a part year in AHEAD's notes, not in the year cell. The figure stays; the trend does not
    read half a year as a full year."""
    from health_data_registry.period_status import PART_YEAR

    body = _workbook(_diagnoses_years())
    reg, eng, _ = _store(tmp_path, body)
    _with_workbook_hash(reg, body)
    series = tools.get_series(
        reg, eng, condition="HIV diagnoses", locations=["Michigan"], source_id=DS, fmt="json"
    )
    by_year = {int(r["year"]): r for r in _table(series)}
    assert by_year[2026]["value"] == 350
    assert str(by_year[2026]["period_status"]).lower().startswith(PART_YEAR)
    assert "preliminary" in str(by_year[2025]["period_status"])
    trend = analysis.get_trend(
        reg, eng, condition="HIV diagnoses", location="Michigan", fit_on="counts", source_id=DS, fmt="json"
    )
    assert isinstance(trend, dict)
    years = {str(r[2]) for r in trend["rows"]}
    fitted = [r for r in trend["rows"] if r[3]]
    assert fitted and all("2026" not in str(r[2]) for r in fitted)
    assert any("2026" in str(r) and "count so far" in str(r) for r in trend["rows"])
    rate_trend = analysis.get_trend(
        reg,
        eng,
        condition="HIV diagnosis rate per 100,000",
        location="Michigan",
        source_id=DS,
        fmt="json",
    )
    assert isinstance(rate_trend, dict)
    left = " ".join(str(x) for row in rate_trend["rows"] for x in row) + " ".join(rate_trend["notes"])
    assert "2026" in left and "covers only through" in left.lower()
    compared = analysis.compare_rates(
        reg,
        eng,
        condition="HIV diagnosis rate per 100,000",
        location="Michigan",
        year=2026,
        other_year=2025,
        source_id=DS,
        fmt="json",
    )
    assert isinstance(compared, dict)
    said = " ".join(str(x) for row in compared["rows"] for x in row) + " ".join(compared["notes"])
    assert "covers only through" in said.lower()
    assert years  # the count trend returned rows
    # The publisher's advice about 2020 and 2025, once each, and the same trend without those years beside the first.
    assert [str(r[9]).split(";")[0] for r in fitted][1] == "the same trend without 2020 and 2025"
    assert [r[3] for r in fitted] == [9, 7]
    said_once = [n for n in trend["notes"] if n.startswith("HHS advises against")]
    assert len(said_once) == 2
    assert any("2020" in n and "is discouraged" in n for n in said_once)
    assert any("2025" in n and "2026" not in n for n in said_once)
    assert "the publisher calls" in str(by_year[2026]["period_status"])
    # include_provisional never puts half a year in a fit of whole years.
    forced = analysis.get_trend(
        reg, eng, condition="HIV diagnosis rate per 100,000", location="Michigan", source_id=DS,
        include_provisional=True, fmt="json",
    )  # fmt: skip
    assert isinstance(forced, dict) and [r[3] for r in forced["rows"]] == [r[3] for r in rate_trend["rows"]]
    assert "4.1" in str(forced["rows"][0][11]) and "never fitted" in str(forced["rows"][0][11])


def test_a_later_workbook_does_not_inherit_the_earlier_part_year_label(tmp_path: Path) -> None:
    """The declaration is tied to the file's sha256: a different file is not labelled from the earlier notes."""
    from health_data_registry.period_status import PART_YEAR, PERIOD_END_UNSTATED

    body = _workbook(_diagnoses_years())
    reg, eng, _ = _store(tmp_path, body)
    series = tools.get_series(
        reg, eng, condition="HIV diagnoses", locations=["Michigan"], source_id=DS, year_start=2026, fmt="json"
    )
    status = str(_table(series)[0]["period_status"])
    assert not status.lower().startswith(PART_YEAR)
    assert status == PERIOD_END_UNSTATED
    trend = analysis.get_trend(
        reg, eng, condition="HIV diagnoses", location="Michigan", fit_on="counts", source_id=DS, fmt="json"
    )
    assert isinstance(trend, dict)
    assert all("2026" not in str(r[2]) for r in trend["rows"] if r[3])  # still never fitted as a whole year


def test_a_second_trend_that_cannot_be_fitted_leaves_the_first_one_standing(tmp_path: Path) -> None:
    """Every case is in 2020, the year HHS discourages: the years left are all zero, which no trend can be fitted to."""
    counts = {2018: 0, 2019: 0, 2020: 5, 2021: 0, 2022: 0}
    rows = [
        _row(state, year, DX, count=n, population=8500000)
        for year, n in counts.items()
        for state in ("Michigan", "Puerto Rico")
    ]
    reg, eng, _ = _store(tmp_path, _workbook(rows))
    trend = analysis.get_trend(
        reg, eng, condition="HIV diagnoses", location="Michigan", fit_on="counts", source_id=DS, fmt="json"
    )
    assert isinstance(trend, dict) and "refused" not in trend, trend
    assert [(r[2], r[3]) for r in trend["rows"]] == [("2018-2022", 5)]
    (why,) = [n for n in trend["notes"] if "is not shown, because" in n]
    assert "the same trend without 2020" in why and "every count is zero" in why


@pytest.mark.parametrize(
    ("row", "change", "rule", "verdict"),
    [
        # PrEP coverage divides two separate estimates, so AHEAD can publish more than 100%.
        (8, {"percentage": 116.7}, "percentage_in_range", "pass"),
        (8, {"percentage": -0.1}, "percentage_in_range", "fail"),
        (4, {"percentage": -0.1}, "percentage_in_range", "fail"),
        # Puerto Rico's diagnoses row given as Michigan's: as many rows as places, with one place missing.
        (1, {"state": "Michigan"}, "every_indicator_year_has_every_place", "fail"),
    ],
)
def test_the_range_and_completeness_rules_on_both_sides(
    row: int, change: dict[str, Any], rule: str, verdict: str
) -> None:
    rows = [{**r, **change} if i == row else r for i, r in enumerate(ROWS)]
    assert _statuses(_workbook(rows))[rule] == verdict


def test_only_an_incidence_answer_says_what_its_bounds_are_is_not_confirmed(
    real: tuple[Registry, Engine, Path],
) -> None:
    """AHEAD's notes don't say what the bounds beside the incidence rate are, so an answer with them says that (#597),
    and an answer about another indicator, which shows no such bounds, doesn't."""
    reg, eng, _ = real

    def said(condition: str) -> bool:
        out = tools.get_series(
            reg, eng, condition=condition, locations=["Michigan"], source_id=DS, fmt="json"
        )
        return "doesn't state that the bounds shown are this rate's" in str(out)

    assert said("HIV incidence rate")
    assert not said("viral suppression")


def test_notes_two_rows_longer_refuse_the_read() -> None:
    """The first row skipped is then a note, not the blank row before the notes. AHEAD's other sheet ends alike."""
    with pytest.raises(ValueError, match="first of the 58 footer rows"):
        _records(_workbook(ROWS, footer=60))


def test_an_answer_says_ahead_s_target_for_the_indicator_it_shows(
    real: tuple[Registry, Engine, Path],
) -> None:
    """AHEAD's own EHE targets travel with its figures (#575): reductions from 2017 beside diagnoses and incidence,
    percentages beside the other indicators, and never the other kind."""
    reg, eng, _ = real

    def said(condition: str) -> str:
        return str(
            tools.get_series(reg, eng, condition=condition, locations=["Michigan"], source_id=DS, fmt="json")
        )

    diagnoses, suppression = said("HIV diagnoses"), said("viral suppression")
    assert "75% by 2025 and 90% by 2030" in diagnoses and "95% for knowledge of status" not in diagnoses
    assert "95% for knowledge of status" in suppression and "75% by 2025" not in suppression
