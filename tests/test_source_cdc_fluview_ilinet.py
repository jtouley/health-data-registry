"""cdc_fluview_ilinet (CDC's ILINet, as FluView Interactive downloads it by a declared POST) through the catalog.

Synthetic records only (hard rule 5): the values below are made up; the column labels, place names and CDC's X are
CDC's own.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import zipfile
from collections.abc import Iterator
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import adapters, tools
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, load_registry
from health_data_registry.source_config import MAX_BODY_BYTES, HttpsFileConfig
from health_data_registry.store import RawFetch, build_snapshot, write_ndjson
from tests.adapters.helpers import fetch_of
from tests.conftest import raw_fetch

ROOT = Path(__file__).resolve().parents[1]
DS = "cdc_fluview_ilinet"
API = "https://gis.cdc.gov/flu2/PostPhase02DataDownload"
HEADER = [
    "REGION TYPE", "REGION", "YEAR", "WEEK", "% WEIGHTED ILI", "%UNWEIGHTED ILI", "AGE 0-4", "AGE 25-49",
    "AGE 25-64", "AGE 5-24", "AGE 50-64", "AGE 65", "ILITOTAL", "NUM. OF PROVIDERS", "TOTAL PATIENTS",
]  # fmt: skip


def _row(*values: str) -> dict[str, str]:
    return dict(zip(HEADER, values, strict=True)) | {
        "document_url": API,
        "document_sha256": "0" * 64,
        "document_retrieved_at": "2026-12-11T00:00:00+00:00",
    }


RECORDS = [
    # The national row: CDC writes X as its place and in the age groups it no longer reports.
    _row("National", "X", "2026", "46", "4.5", "4.4", "900", "1000", "X", "1200", "500", "600", "4200", "4000",
         "95000"),
    _row("National", "X", "2025", "46", "2.5", "2.4", "500", "600", "X", "700", "300", "350", "2450", "3900",
         "102000"),
    # An HHS region leaves an age column empty where the national row writes X.
    _row("HHS Regions", "Region 5", "2026", "46", "4.1", "4.0", "90", "100", "", "120", "50", "60", "420", "400",
         "10500"),
    # A state: X in place of the weighted percent and every age group; its unweighted percent is published.
    _row("States", "Michigan", "2026", "46", "X", "3.9", "X", "X", "X", "X", "X", "X", "150", "60", "3850"),
    _row("States", "Michigan", "2025", "46", "X", "2.1", "X", "X", "X", "X", "X", "X", "80", "58", "3800"),
    # A jurisdiction withheld for the season: X in every column.
    _row("States", "Alaska", "2026", "1", "X", "X", "X", "X", "X", "X", "X", "X", "X", "X", "X"),
]  # fmt: skip


@pytest.fixture
def real(tmp_path: Path) -> tuple[Registry, Engine, Path]:
    reg = load_registry(ROOT)
    lake = tmp_path / "lake"
    lake.mkdir()
    f = tmp_path / "p.ndjson"
    write_ndjson(f, RECORDS)
    build_snapshot(lake, reg.get(DS), [raw_fetch(API, RECORDS)], [f])
    return reg, Engine(registry=reg, lake=lake), lake


def _rows(out: Any) -> list[dict[str, str]]:
    text = out if isinstance(out, str) else out.render("csv")
    return list(csv.DictReader(line for line in io.StringIO(text) if not line.startswith("#")))


def _sql(eng: Engine, sql: str) -> list[list[Any]]:
    out = tools.query_sql(eng, sql, fmt="json")
    assert isinstance(out, dict) and "rows" in out, out
    return [list(r) for r in out["rows"]]


# ------------------------------------------------------------------------------------------- the declared request


def _request() -> Any:
    cfg = load_registry(ROOT).get(DS).entry.source.config()
    assert isinstance(cfg, HttpsFileConfig) and cfg.request is not None
    return cfg.request


def test_one_body_per_region_type_each_with_every_fluview_season() -> None:
    bodies = [json.loads(p) for p in _request().payloads()]
    assert [b["RegionTypeId"] for b in bodies] == [3, 1, 5]  # national, HHS regions, states
    assert all(b["DatasourceDT"] == [{"ID": 1, "Name": "ILINet"}] for b in bodies)
    assert all(b["AppVersion"] == "Public" for b in bodies)
    # FluView's season ids 37 (1997-98) to 66 (2026-27), the same list in every body, as whole JSON values.
    seasons = [{"ID": n, "Name": str(n)} for n in range(37, 67)]
    assert all(b["SeasonsDT"] == seasons for b in bodies)
    national, hhs, states = (b["SubRegionsDT"] for b in bodies)
    assert national == [{"ID": 0, "Name": ""}]
    assert hhs == [{"ID": n, "Name": str(n)} for n in range(1, 11)]
    ids = [r["ID"] for r in states]
    assert ids == [*range(1, 52), 52, 54, 55, 56, 58, 59] and all(r["Name"] == str(r["ID"]) for r in states)
    assert all(len(p) <= MAX_BODY_BYTES for p in _request().payloads())


def test_the_bodies_are_sent_to_the_api_url_as_json() -> None:
    entry = load_registry(ROOT).get(DS).entry
    assert entry.source.api_url == API and _request().content_type.startswith("application/json")


def _zip(csv_text: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("ILINet.csv", csv_text)
    return buf.getvalue()


def _download(*lines: str) -> bytes:
    title = "PERCENTAGE OF VISITS FOR INFLUENZA-LIKE-ILLNESS REPORTED BY SENTINEL PROVIDERS"
    return _zip("\n".join([title, ",".join(HEADER), *lines]) + "\n")


class _Site:
    """A fake FluView: answers each declared body, in order, as the bound getter would."""

    def __init__(self, answers: list[bytes]) -> None:
        self.answers = answers

    def __call__(self, url: str) -> RawFetch:
        raise AssertionError("a plain GET is never sent to a declared POST source")

    def for_source(self, source: Any) -> Any:
        return self

    def declared_for(self, source: Any) -> Any:
        def send(url: str) -> Iterator[RawFetch]:
            # As crawl.fetcher's: called with the checked api_url, one fetch per body as each answer is read.
            for i, body in enumerate(source.config().request.payloads()):
                raw = fetch_of(url, self.answers[i])
                yield RawFetch(url=raw.url, content=raw.content, sha256=raw.sha256,
                               retrieved_at=raw.retrieved_at, method="POST", request_index=i,
                               request_sha256=hashlib.sha256(body).hexdigest())  # fmt: skip

        return send


def test_the_reader_skips_the_title_line_and_keeps_every_value_as_sent() -> None:
    entry = load_registry(ROOT).get(DS).entry
    site = _Site([
        _download("National,X,2026,46,4.5,4.4,900,1000,X,1200,500,600,4200,4000,95000"),
        _download("HHS Regions,Region 5,2026,46,4.1,4.0,90,100,,120,50,60,420,400,10500"),
        _download("States,Michigan,2026,46,X,3.9,X,X,X,X,X,X,150,60,3850"),
    ])  # fmt: skip
    pages = list(adapters.pages(entry, site))
    recs = [r for p in pages for r in p.records]
    assert [r["REGION"] for r in recs] == ["X", "Region 5", "Michigan"]
    assert recs[0]["AGE 25-64"] == "X" and recs[1]["AGE 25-64"] == "" and recs[2]["% WEIGHTED ILI"] == "X"
    assert [p.fetch.request_index for p in pages] == [0, 1, 2]
    assert {p.fetch.method for p in pages} == {"POST"}


# ------------------------------------------------------------------------------------------- routing


def test_an_ili_question_routes_here() -> None:
    reg = load_registry(ROOT)
    for q in (
        "influenza-like illness in Michigan",
        "ILI by state weekly",
        "flu-like illness in Michigan clinics",
    ):
        rows = _rows(tools.suggest_datasets(reg, q))
        row = next(r for r in rows if r["source_id"] == DS)
        assert row["can_answer"] in ("yes", "unknown"), (q, row)


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("Percent of ED visits for influenza by state during 2024", "cdc_nssp_ed_trajectories"),
        ("National RSV test positivity week by week", "cdc_nrevss_positivity"),
        ("Influenza hospitalization rates by age group for the 2019-20 season", "cdc_respnet"),
        ("flu vaccination coverage in Michigan", "cdc_fluvaxview_coverage"),
    ],
)
def test_other_flu_questions_still_go_to_their_sources_first(question: str, expected: str) -> None:
    out = tools.search_datasets(load_registry(ROOT), topic=question, limit=20, fmt="json")
    assert isinstance(out, dict)
    at = out["columns"].index("source_id")
    ranked = [r[at] for r in out["rows"]]
    assert ranked[0] == expected and (DS not in ranked or ranked.index(DS) > 0)
    offered = [r["source_id"] for r in _rows(tools.suggest_datasets(load_registry(ROOT), question))
               if r["can_answer"] in ("yes", "unknown")]  # fmt: skip
    assert DS not in offered or offered.index(DS) > offered.index(expected)


def _series(eng: Engine, reg: Registry, **kw: Any) -> list[dict[str, Any]]:
    out = tools.get_series(reg, eng, condition="influenza-like illness", source_id=DS, fmt="json", **kw)
    assert isinstance(out, dict) and "rows" in out, out
    return [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]


def test_get_series_reads_a_state_week_by_week(real: tuple[Registry, Engine, Path]) -> None:
    reg, eng, _ = real
    got = _series(eng, reg, locations=["Michigan"])
    # Each week by the Saturday that ends it (MMWR 2026 week 46 ends 21 Nov 2026; 2025 week 46 ends 15 Nov 2025),
    # the unweighted percent CDC publishes for a state.
    assert {(r["year"], r["value"]) for r in got} == {(date(2026, 11, 21), 3.9), (date(2025, 11, 15), 2.1)}
    assert {r["measure"] for r in got} == {"percent"} and all(r["lower"] is None for r in got)


def test_a_withheld_week_has_no_number_and_keeps_its_x(real: tuple[Registry, Engine, Path]) -> None:
    reg, eng, _ = real
    (row,) = _series(eng, reg, locations=["Alaska"])
    assert row["value"] is None and row["flag"] == "X"


def test_an_hhs_region_is_found_by_cdcs_own_name(real: tuple[Registry, Engine, Path]) -> None:
    """geo.py doesn't know HHS regions, so a region is matched by the label CDC gives it ('Region 5'), as a
    territory is ('Virgin Islands'): the region rows the by-place series includes can be asked for."""
    reg, eng, _ = real
    (row,) = _series(eng, reg, locations=["Region 5"])
    assert (row["location"], row["year"], row["value"]) == ("Region 5", date(2026, 11, 21), 4.0)


def test_the_national_series_reads_cdcs_weighted_percent_without_a_place(
    real: tuple[Registry, Engine, Path],
) -> None:
    reg, eng, _ = real
    got = _series(eng, reg)
    national = {r["year"]: r["value"] for r in got if "United States" in r["condition"]}
    assert national == {date(2026, 11, 21): 4.5, date(2025, 11, 15): 2.5}


def _weeks(place: str, first_year: int, last_year: int, value: Any) -> list[dict[str, str]]:
    return [
        _row(
            "States",
            place,
            str(y),
            str(w),
            "X",
            str(value(y, w)),
            "X",
            "X",
            "X",
            "X",
            "X",
            "X",
            "10",
            "5",
            "300",
        )
        for y in range(first_year, last_year + 1)
        for w in range(1, 31)
    ]


def test_check_signal_reads_the_weekly_percent(tmp_path: Path) -> None:
    """check_signal reads the 4-week mean of a weekly published percent by each week's date: Michigan's percent
    held near 2 for five years, then 6 in weeks 17-20 of 2026, is above CDC-style historical limits."""
    from health_data_registry import analysis

    reg = load_registry(ROOT)
    rows = _weeks(
        "Michigan", 2020, 2026, lambda y, w: 6.0 if y == 2026 and 17 <= w <= 20 else 2.0 + (w % 3) / 10
    )
    rows += RECORDS[:3]  # a national and an HHS region row, which every load has
    lake = tmp_path / "lake"
    lake.mkdir()
    f = tmp_path / "p.ndjson"
    write_ndjson(f, rows)
    build_snapshot(lake, reg.get(DS), [raw_fetch(API, rows)], [f])
    eng = Engine(registry=reg, lake=lake)
    out = analysis.check_signal(
        reg, eng, condition="influenza-like illness", location="Michigan", year=2026, week=20, source_id=DS,
        fmt="json",
    )  # fmt: skip
    assert isinstance(out, dict) and out.get("rows"), out
    at = {c: i for i, c in enumerate(out["columns"])}
    (row,) = [r for r in out["rows"] if r[at["location"]] == "Michigan"]
    assert row[at["current_4_week_mean"]] == 6.0
    assert str(row[at["signal"]]).startswith("above historical limits")
    # CDC's advice about comparing seasons, once; and not for a trend over a few weeks of one season.
    (advice,) = [n for n in out["notes"] if n.startswith("CDC advises against comparing places or years")]
    assert "between regions and seasons" in advice
    trend = analysis.get_trend(
        reg, eng, condition="influenza-like illness", location="Michigan", source_id=DS, fmt="json"
    )
    assert isinstance(trend, dict) and trend["rows"]
    assert not any(n.startswith("CDC advises") for n in trend["notes"])
    adjusted = analysis.age_adjust(
        reg, eng, condition="influenza-like illness", location="Michigan", year=2025, source_id=DS, fmt="json"
    )
    assert isinstance(adjusted, dict) and any(n.startswith("CDC advises") for n in adjusted["notes"])


# ------------------------------------------------------------------------------------------- the contract's rules


def _quality(tmp_path: Path, rows: list[dict[str, str]]) -> dict[str, str]:
    reg = load_registry(ROOT)
    lake = tmp_path / "lake"
    lake.mkdir()
    f = tmp_path / "p.ndjson"
    write_ndjson(f, rows)
    m = build_snapshot(lake, reg.get(DS), [raw_fetch(API, rows)], [f])
    assert m.quality["rule_errors"] == []
    return {r["test"]: r["status"] for r in m.quality["results"]}


def test_every_contract_rule_passes_on_publisher_shaped_rows(tmp_path: Path) -> None:
    """Every rule the contract writes passes (the fill-rate checks, on a handful of synthetic rows, are not its)."""
    status = _quality(tmp_path, RECORDS)
    assert {t for t, st in status.items() if st != "pass" and not t.startswith("fill_rate_")} == set(), status


def _percent_sign(r: dict[str, str]) -> dict[str, str]:
    if r["REGION TYPE"] == "National":
        return r
    return {**r, "%UNWEIGHTED ILI": r["%UNWEIGHTED ILI"] + "%"}


@pytest.mark.parametrize(
    ("rows", "rule"),
    [
        # An empty answer to the state or the HHS region body: every other check would pass.
        ([r for r in RECORDS if r["REGION TYPE"] != "States"], "state_rows_present"),
        ([r for r in RECORDS if r["REGION TYPE"] != "HHS Regions"], "hhs_region_rows_present"),
        # A format change in the by-place percent moves every value to its flag.
        ([_percent_sign(r) for r in RECORDS], "place_percents_present"),
    ],
)
def test_a_lost_place_type_or_place_percent_fails_its_check(
    tmp_path: Path, rows: list[dict[str, str]], rule: str
) -> None:
    assert _quality(tmp_path, rows)[rule] == "fail"


def test_a_load_whose_weeks_stopped_warns(tmp_path: Path) -> None:
    """The declared seasons end with 2026-27: a load fetched long after its newest week still succeeds, and the
    timeliness rule on the data (not on the load) warns."""
    rows = [{**r, "document_retrieved_at": "2027-10-30T00:00:00+00:00"} for r in RECORDS]
    assert _quality(tmp_path, rows)["newest_week_within_three_weeks_of_load"] == "warn"


# ------------------------------------------------------------------------------------------- the table


def test_x_is_never_a_zero_and_is_kept_beside_the_empty_number(real: tuple[Registry, Engine, Path]) -> None:
    _, eng, _ = real
    got = _sql(eng, f"SELECT region, unweighted_ili_percent, unweighted_ili_percent_flag, ili_visits_total, "
                    f"ili_visits_total_flag FROM {DS} WHERE region = 'Alaska'")  # fmt: skip
    assert got == [["Alaska", None, "X", None, "X"]]
    mi = _sql(eng, f"SELECT weighted_ili_percent, weighted_ili_percent_flag, unweighted_ili_percent FROM {DS} "
                   "WHERE region = 'Michigan' AND mmwr_year = 2026")  # fmt: skip
    assert mi == [[None, "X", 3.9]]


def test_an_empty_cell_stays_empty_with_no_flag(real: tuple[Registry, Engine, Path]) -> None:
    _, eng, _ = real
    got = _sql(
        eng, f"SELECT ili_visits_age_25_64, ili_visits_age_25_64_flag FROM {DS} WHERE region = 'Region 5'"
    )
    assert got == [[None, None]]


def test_the_national_row_is_kept_with_cdcs_x_as_its_place(real: tuple[Registry, Engine, Path]) -> None:
    _, eng, _ = real
    out = eng.query_metric(
        DS,
        "weekly_weighted_ili_percent",
        filters={"place_type": "National"},
        group_by=["mmwr_year", "mmwr_week"],
    )
    assert "sum(" not in out["sql"].lower()
    at = {c: i for i, c in enumerate(out["columns"])}
    got = {
        (r[at["mmwr_year"]], r[at["mmwr_week"]]): r[at["weekly_weighted_ili_percent"]] for r in out["rows"]
    }
    assert got == {(2026, 46): 4.5, (2025, 46): 2.5}


def test_weeks_are_never_added_into_one_figure(real: tuple[Registry, Engine, Path]) -> None:
    """Asked with no week, each week's figure comes back on its own row with its week beside it (ADR 0018), never
    added up into one."""
    _, eng, _ = real
    out = eng.query_metric(DS, "weekly_ili_visits", filters={"place": "Michigan"})
    assert sorted(r[0] for r in out["rows"]) == [80, 150]
    assert "breakdown_week_ending" in out["columns"] and "never added up" in out["method"]


def test_lake_live_and_dbt_staging_give_the_same_rows_and_week_dates(
    real: tuple[Registry, Engine, Path],
) -> None:
    """The mmwr_week_ending step runs in the one shared projection, so the lake, the live read and the generated
    dbt staging model give the same rows, each with the same week_end."""
    import duckdb

    from health_data_registry.live import load_live
    from health_data_registry.transform_gen import PROVENANCE, staging_sql

    reg, _eng, lake = real
    ds = reg.get(DS)
    names = ", ".join(f'"{c.name}"' for c in ds.contract.columns)
    con = duckdb.connect(str(next(lake.rglob("data.duckdb"))), read_only=True)
    lake_rows = sorted(con.execute(f"SELECT {names} FROM {DS}").fetchall(), key=str)
    con.close()
    mem = duckdb.connect()
    load_live(mem, ds, [dict(r) for r in RECORDS])
    live_rows = sorted(mem.execute(f"SELECT {names} FROM {DS}").fetchall(), key=str)
    raw = duckdb.connect()
    cols = [*RECORDS[0], *PROVENANCE]
    raw.execute("CREATE TABLE raw_ili (" + ", ".join(f'"{c}" VARCHAR' for c in cols) + ")")
    raw.executemany(f"INSERT INTO raw_ili VALUES ({', '.join('?' for _ in cols)})",
                    [[*r.values(), *("x" for _ in PROVENANCE)] for r in RECORDS])  # fmt: skip
    sql = staging_sql(ds).replace(f"{{{{ source('raw', '{DS}') }}}}", "raw_ili")
    dbt_rows = sorted(raw.execute(f"SELECT {names} FROM ({sql})").fetchall(), key=str)
    assert lake_rows == live_rows == dbt_rows
    assert {r[2:5] for r in lake_rows} >= {(2026, 46, date(2026, 11, 21)), (2026, 1, date(2026, 1, 10))}


def test_the_united_states_asked_by_name_reads_cdcs_weighted_percent(
    real: tuple[Registry, Engine, Path],
) -> None:
    # #672: the answer used to say the source had no rows for the United States.
    reg, eng, _ = real
    got = _series(eng, reg, locations=["United States"])
    assert {r["value"] for r in got} == {4.5, 2.5}
    assert all(str(r["location"]).startswith("the United States as a whole") for r in got)


def test_the_united_states_beside_a_state_is_not_told_the_state_has_no_rows(
    real: tuple[Registry, Engine, Path],
) -> None:
    reg, eng, _ = real
    out = tools.get_series(
        reg,
        eng,
        condition="influenza-like illness",
        locations=["United States", "Region 5"],
        source_id=DS,
        fmt="json",
    )
    assert isinstance(out, dict) and not any("has no rows for: Region 5" in n for n in out["notes"]), out[
        "notes"
    ]
