"""ahead_ehe_jurisdictions (AHEAD's Ending the HIV Epidemic indicators, Jurisdiction totals sheet: the EHE counties) through the real catalog.

Synthetic rows only (hard rule 5): the figures are made up; the sheet layout (a note on row 1, the header on row 2,
two blank rows and AHEAD's notes after the data), the column names and the labels are AHEAD's. The workbook is read
through the catalog's own https_file config, then stored and queried as the server does.
"""

from __future__ import annotations

import csv
import hashlib
import io
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb
import pytest

from health_data_registry import tools
from health_data_registry.adapters import with_document
from health_data_registry.adapters.https_file import read_records
from health_data_registry.crawl import LiveOnly, refresh_dataset
from health_data_registry.live import LiveProvenance, load_live
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, load_registry
from health_data_registry.source_config import HttpsFileConfig
from health_data_registry.staging import PublisherDataRefused
from health_data_registry.store import RawFetch
from tests.adapters.helpers import xlsx_bytes

ROOT = Path(__file__).resolve().parents[1]
DS = "ahead_ehe_jurisdictions"
URL = "https://ahead-files.hiv.gov/AHEAD_data_all_latest.xlsx"
# The provenance a live read's rows carry (live.live_provenance): a snapshot id and the raw sha256s.
PROV = LiveProvenance("live-20261211T120000Z-test", ("c" * 64,))
HEADER = [
    "state", "county", "year", "indicator", "metric", "count", "count_lower_confidence_bound",
    "count_upper_confidence_bound", "rate_per_100000", "percentage", "percentage_lower_confidence_bound",
    "percentage_upper_confidence_bound", "relative_standard_error", "population", "population_description",
]  # fmt: skip
DX = ("Diagnoses", "New diagnoses", "Total persons alive")
INC = ("Incidence", "Estimated incidence", "Total persons alive")
VS = ("Viral suppression", "VL below 200 copies per milliliter", "Living diagnosed")
PREP = ("PrEP coverage", "Number prescribed PrEP", "Number with PrEP indications")


# Made-up, county-sized figures (hard rule 5). Two counties share California, as six EHE counties do on AHEAD's
# sheet, so the rules keyed on the place (state and county together) are tested where a state alone would pass.
STATE_OF = {
    "Wayne County": "Michigan",
    "San Juan Municipio": "Puerto Rico",
    "Los Angeles County": "California",
    "Orange County (CA)": "California",
}


def _row(county: str, year: int, ind: tuple[str, str, str], **v: float | int) -> dict[str, Any]:
    r: dict[str, Any] = dict.fromkeys(HEADER)
    r.update(
        state=STATE_OF[county],
        county=county,
        year=year,
        indicator=ind[0],
        metric=ind[1],
        population_description=ind[2],
    )
    r.update({k: x for k, x in v.items()})
    return r


ROWS = [
    _row("Wayne County", 2023, DX, count=300, rate_per_100000=20.7, population=1450000),
    _row("San Juan Municipio", 2023, DX, count=50, rate_per_100000=17.2, population=290000),
    _row(
        "Wayne County",
        2023,
        INC,
        count=290,
        count_lower_confidence_bound=250,
        count_upper_confidence_bound=330,
        rate_per_100000=20.0,
        percentage_lower_confidence_bound=17.2,
        percentage_upper_confidence_bound=22.8,
        relative_standard_error=7.0,
        population=1450000,
    ),  # fmt: skip
    _row("San Juan Municipio", 2023, INC, population=290000),  # every figure empty (note IX.a)
    _row("Wayne County", 2023, VS, count=4500, percentage=75.0, population=6000),
    _row("Wayne County", 2024, VS, count=4560, percentage=76.0, population=6000),
    _row("San Juan Municipio", 2023, VS),
    _row("San Juan Municipio", 2024, VS, count=2000, percentage=80.0, population=2500),
    _row("Wayne County", 2023, PREP, count=1200, percentage=20.0, population=6000),
    _row("San Juan Municipio", 2023, PREP, count=250, percentage=12.5, population=2000),
    _row("Los Angeles County", 2023, DX, count=1500, rate_per_100000=17.4, population=8600000),
    _row("Orange County (CA)", 2023, DX, count=250, rate_per_100000=9.1, population=2750000),
    _row("Los Angeles County", 2023, INC, count=1400, rate_per_100000=16.3, population=8600000),
    _row("Orange County (CA)", 2023, INC, count=220, rate_per_100000=8.0, population=2750000),
    _row("Los Angeles County", 2023, VS, count=33000, percentage=66.0, population=50000),
    _row("Orange County (CA)", 2023, VS, count=5000, percentage=71.4, population=7000),
    _row("Los Angeles County", 2024, VS, count=33500, percentage=67.0, population=50000),
    _row("Orange County (CA)", 2024, VS, count=5100, percentage=72.9, population=7000),
    _row("Los Angeles County", 2023, PREP, count=30000, percentage=40.0, population=75000),
    _row("Orange County (CA)", 2023, PREP, count=3000, percentage=25.0, population=12000),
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
    return xlsx_bytes(grid, sheet="Jurisdiction totals")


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


def _csv(out: Any) -> list[dict[str, str]]:
    text = out if isinstance(out, str) else out.render("csv")
    return list(csv.DictReader(line for line in io.StringIO(text) if not line.startswith("#")))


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
    with pytest.raises(LiveOnly, match="no copy is ever stored"):
        refresh_dataset(ds, lake, _get(_workbook(ROWS)), max_rows=200)
    assert not lake.exists() or not any(lake.rglob("*"))


def test_the_footer_and_the_header_row_come_from_the_catalog() -> None:
    records, provenance, _ = _records(_workbook(ROWS))
    assert len(records) == len(ROWS)
    assert provenance["skipped_footer_rows"] == "58"
    assert {(r["state"], r["county"]) for r in records} == {(st, co) for co, st in STATE_OF.items()}
    assert not any(str(r["state"]).strip().endswith("technical note.") for r in records)


# ------------------------------------------------------------------------------------- the clinician's answer


def test_viral_suppression_and_prep_for_wayne_county_as_published(
    real: tuple[Registry, Engine, Path],
) -> None:
    reg, eng, _ = real
    vs = tools.get_series(
        reg, eng, condition="HIV viral suppression", locations=["Wayne County"], source_id=DS, fmt="json"
    )
    assert [(r["year"], r["value"]) for r in _table(vs)] == [(2023, 75.0), (2024, 76.0)]
    assert {r["measure"] for r in _table(vs)} == {"percent"}
    prep = tools.get_series(
        reg, eng, condition="PrEP coverage", locations=["Wayne County"], source_id=DS, fmt="json"
    )
    assert [(r["year"], r["value"]) for r in _table(prep)] == [(2023, 20.0)]
    assert isinstance(prep, dict)
    notes = " ".join(prep["notes"])
    assert "IQVIA" in notes and "advises against citing" in notes
    assert "not clinic, Ryan White or other programme service data" in notes


def test_incidence_keeps_its_published_interval(real: tuple[Registry, Engine, Path]) -> None:
    reg, eng, _ = real
    out = tools.get_series(
        reg,
        eng,
        condition="estimated new HIV infections",
        locations=["Wayne County"],
        source_id=DS,
        fmt="json",
    )
    assert [(r["year"], r["value"], r["lower"], r["upper"]) for r in _table(out)] == [
        (2023, 290.0, 250.0, 330.0)
    ]


def test_an_empty_cell_is_shown_as_unpublished_never_zero(real: tuple[Registry, Engine, Path]) -> None:
    reg, eng, _ = real
    out = tools.get_series(
        reg,
        eng,
        condition="HIV viral suppression",
        locations=["San Juan Municipio"],
        source_id=DS,
        fmt="json",
    )
    rows = {r["year"]: r for r in _table(out)}
    assert rows[2024]["value"] == 80.0
    assert rows[2023]["value"] is None and rows[2023]["value"] != 0


def test_a_viral_suppression_question_in_wayne_county_is_not_refused() -> None:
    """Counties aren't in the place lookup yet (#223), so a county question is at best 'unknown', as for SVI.
    'Wayne County, Michigan' is read as also asking for the state and refused today: #681."""
    rows = {
        r["source_id"]: r
        for r in _csv(tools.suggest_datasets(load_registry(ROOT), "HIV viral suppression in Wayne County"))
    }
    assert rows[DS]["can_answer"] == "unknown", rows[DS]
    assert rows["ahead_ehe_indicators"]["can_answer"] == "no"  # the state sheet goes down to states only


# ------------------------------------------------------------------------------- the footer guard, both ways


def test_a_longer_footer_leaves_a_blank_row_as_data_and_the_load_is_refused(tmp_path: Path) -> None:
    """AHEAD's notes grow by one row: the catalog still skips 58, so a blank row before the notes is read as data,
    with no state, and the load is refused rather than served with a row that isn't AHEAD's."""
    with pytest.raises(PublisherDataRefused, match="empty value in state"):
        _loaded(_workbook(ROWS, footer=59))


def test_a_shorter_footer_cuts_a_data_row_and_the_completeness_rule_fails() -> None:
    """AHEAD's notes shrink by one row: the last data row is skipped as if it were a note, and the rule names it.
    A live read serves what it has with the failed check as a caveat (as for WHO's live sources), never silently."""
    assert _statuses(_workbook(ROWS))["every_indicator_year_has_every_place"] == "pass"
    assert _statuses(_workbook(ROWS, footer=57))["every_indicator_year_has_every_place"] == "fail"


# ------------------------------------------------------------------------- each contract rule, on its row


@pytest.mark.parametrize(
    ("change", "rule"),
    [
        ({2: {"count": 695}}, "incidence_rounded_to_ten"),
        ({4: {"percentage": 101.0}}, "percentage_in_range"),
        ({0: {"percentage": 5.0}}, "percentage_only_for_share_indicators"),
        ({i: {"count": None} for i in (0, 1, 10, 11)}, "diagnoses_count_filled"),
        ({4: {"indicator": "Retention in care"}}, "indicator_is_one_of_the_six"),
        ({4: {"indicator": "Viral suppression "}}, "indicator_is_one_of_the_six"),
        ({4: {"metric": "VL below 200 copies/mL"}}, "counted_is_one_of_the_six"),
        ({2: {"relative_standard_error": 61.0}}, "nothing_shown_above_rse_50"),
        ({4: {"county": "Wayne County "}}, "county_is_one_of_the_fifty"),
        ({1: {"county": "Washington, DC"}}, "county_is_one_of_the_fifty"),
    ],
)
def test_each_error_rule_fails_on_the_row_it_names(change: dict[int, dict[str, Any]], rule: str) -> None:
    assert _statuses(_workbook(ROWS))[rule] == "pass"
    rows = [{**r, **change.get(i, {})} for i, r in enumerate(ROWS)]
    assert _statuses(_workbook(rows))[rule] == "fail"


def test_a_county_missing_in_a_state_with_two_fails_the_completeness_rule() -> None:
    """The rule counts places (state and county together), so California's two counties are two places: Orange
    County (CA) missing from 2023 diagnoses fails it, and so does Los Angeles County's row repeated in its place,
    which a count of rows (or of states) would pass."""
    missing = [r for i, r in enumerate(ROWS) if i != 11]
    assert _statuses(_workbook(missing))["every_indicator_year_has_every_place"] == "fail"
    masked = [ROWS[10] if i == 11 else r for i, r in enumerate(ROWS)]
    got = _statuses(_workbook(masked))
    assert got["every_indicator_year_has_every_place"] == "fail"
    assert got["one_row_per_county_year_and_indicator"] == "warn"


def test_a_county_name_in_two_states_is_flagged() -> None:
    """The series are keyed by the county name alone: one name under two states would merge two places' rows."""
    assert _statuses(_workbook(ROWS))["county_names_one_place"] == "pass"
    rows = [{**r, **({"state": "Florida"} if i == 11 else {})} for i, r in enumerate(ROWS)]
    assert _statuses(_workbook(rows))["county_names_one_place"] == "warn"


def test_a_question_about_a_state_never_fetches_this_source() -> None:
    """The county column lists its 50 places, so a question about Michigan (read from ahead_ehe_indicators) never
    downloads the workbook again for this source; a question about Wayne County does."""
    ds = load_registry(ROOT).get(DS)
    s = ds.semantic.series[0]
    assert not tools.may_hold_places(ds, s, ["Michigan"])
    assert tools.may_hold_places(ds, s, ["Wayne County"])
    assert tools.may_hold_places(ds, s, ["Orange County (CA)"])


def test_one_empty_diagnoses_cell_is_kept_and_does_not_block_the_rest(tmp_path: Path) -> None:
    """Note IX.a: any cell can be empty. One empty diagnoses count is served as unpublished, never zero, and every
    other row still loads; the fill-rate rule blocks only a column empty in every Diagnoses row."""
    rows = [{**r, **({"count": None} if i == 1 else {})} for i, r in enumerate(ROWS)]
    reg, eng, _ = _store(tmp_path, _workbook(rows))
    out = tools.get_series(
        reg, eng, condition="HIV diagnoses", locations=["San Juan Municipio"], source_id=DS, fmt="json"
    )
    assert [(r["year"], r["value"]) for r in _table(out)] == [(2023, None)]


def test_prep_coverage_above_100_is_shown_as_published_and_passes_the_range_rule(
    tmp_path: Path,
) -> None:
    """New York County's PrEP coverage was 102%, 116.7% and 101.1% for 2021-2023: an IQVIA count over a separate 2018 estimate
    of people with indications (note XIV.c). It is kept as published; only the share indicators counted inside their
    own denominator are held to 0-100."""
    rows = [
        {
            **r,
            **(
                {"count": 1170, "percentage": 117.0, "population": 1000}
                if r["indicator"] == "PrEP coverage" and r["state"] == "Michigan"
                else {}
            ),
        }
        for r in ROWS
    ]
    assert _statuses(_workbook(rows))["percentage_in_range"] == "pass"
    reg, eng, _ = _store(tmp_path, _workbook(rows))
    out = tools.get_series(
        reg, eng, condition="PrEP coverage", locations=["Wayne County"], source_id=DS, fmt="json"
    )
    assert [(r["year"], r["value"]) for r in _table(out)] == [(2023, 117.0)]
    over = [
        {
            **r,
            **(
                {"count": 6375, "percentage": 106.25}
                if r["indicator"] == "Viral suppression" and r["state"] == "Michigan" and r["year"] == 2023
                else {}
            ),
        }
        for r in ROWS
    ]
    assert _statuses(_workbook(over))["percentage_in_range"] == "fail"


def test_the_county_is_the_place_and_never_its_state() -> None:
    ds = load_registry(ROOT).get(DS)
    assert ds.entry.geography == ["county"] and ds.entry.gbd.location_column is None
    assert {s.location_dimension for s in ds.semantic.series} == {"county"}
