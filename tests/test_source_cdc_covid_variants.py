"""cdc_covid_variants (CDC SARS-CoV-2 variant proportions, data.cdc.gov jr58-6ysp) through the real catalog.

Synthetic records only (hard rule 5): the values below are made up; the field names and codes are the publisher's.
"""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path
from typing import Any

import duckdb
import pytest

from health_data_registry import published, quality, tools
from health_data_registry.query import Engine, compile_metric
from health_data_registry.registry import Registry, load_registry
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import raw_fetch

ROOT = Path(__file__).resolve().parents[1]
DS = "cdc_covid_variants"


def _rec(
    region: str,
    week: str,
    variant: str,
    share: str,
    interval: tuple[str, str] | None,
    flag: str,
    model: str,
    period: str,
    release: str,
) -> dict[str, str]:
    """One row as Socrata sends it: text dates with a midnight time, and no interval fields when CDC gives none."""
    r = {
        "usa_or_hhsregion": region,
        "week_ending": f"{week} 00:00:00",
        "variant": variant,
        "share": share,
        "count_lt10": flag,
        "modeltype": model,
        "time_interval": period,
        "creation_date": f"{release} 00:00:00",
    }
    if interval is not None:
        r["share_lo"], r["share_hi"] = interval
    return r


RECORDS = [
    # The same period in two releases: the newer one restates it.
    _rec("5", "2026-09-26", "XFG", "0.30", ("0.20", "0.41"), "1.0", "empiric", "4_week", "2026-10-23"),
    _rec("5", "2026-09-26", "XFG", "0.32", ("0.22", "0.43"), "1.0", "empiric", "4_week", "2026-11-20"),
    _rec("5", "2026-10-24", "XFG", "0.25", ("0.15", "0.38"), "1", "empiric", "4_week", "2026-11-20"),
    _rec("5", "2026-10-24", "PJ.2.1", "0.40", ("0.29", "0.52"), "1", "empiric", "4_week", "2026-11-20"),
    _rec("USA", "2026-10-24", "XFG", "0.21", ("0.18", "0.24"), "0", "empiric", "4_week", "2026-11-20"),
    # A Nowcast for the same place: a separate series, never mixed with the empiric one.
    _rec("5", "2026-04-11", "XFG", "0.55", ("0.40", "0.70"), "NULL", "smoothed", "4_week", "2026-04-10"),
    # A weighted 2-week estimate CDC flags and gives no interval for.
    _rec("5", "2025-05-24", "XFG", "0.01", None, "1.0", "weighted", "biweekly", "2025-06-20"),
    # PJ.2.1 listed for 2026-08-29 in the older release only: the newer one folds it into its parent or Other and
    # lists XFG for that period, so the newest release for the period is 2026-11-20, which has no PJ.2.1 row.
    _rec("5", "2026-08-29", "PJ.2.1", "0.05", ("0.01", "0.15"), "1", "empiric", "4_week", "2026-10-23"),
    _rec("5", "2026-08-29", "XFG", "0.60", ("0.45", "0.74"), "1", "empiric", "4_week", "2026-11-20"),
    # A weighted 1-week estimate (releases to May 2023): its own series.
    _rec("5", "2023-04-15", "XFG", "0.02", ("0.01", "0.04"), "0", "weighted", "weekly", "2023-05-05"),
    # An empiric estimate for the Nowcast's period, from a later release: the two kinds stay apart.
    _rec("5", "2026-04-11", "XFG", "0.50", ("0.38", "0.62"), "1", "empiric", "4_week", "2026-11-20"),
]


@pytest.fixture
def real(tmp_path: Path) -> tuple[Registry, Engine, Path]:
    reg = load_registry(ROOT)
    lake = tmp_path / "lake"
    lake.mkdir()
    f = tmp_path / "p.ndjson"
    write_ndjson(f, RECORDS)
    build_snapshot(
        lake, reg.get(DS), [raw_fetch("https://data.cdc.gov/resource/jr58-6ysp.json", RECORDS)], [f]
    )
    return reg, Engine(registry=reg, lake=lake), lake


def _rows(out: Any) -> list[dict[str, str]]:
    text = out if isinstance(out, str) else out.render("csv")
    return list(csv.DictReader(line for line in io.StringIO(text) if not line.startswith("#")))


def _series(out: Any) -> list[dict[str, Any]]:
    assert isinstance(out, dict) and "rows" in out, out
    rows = [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]
    return [{**r, "year": str(r["year"])} for r in rows]


def test_a_variant_question_routes_here() -> None:
    reg = load_registry(ROOT)
    rows = _rows(tools.suggest_datasets(reg, "Which COVID variant is dominant in HHS region 5 now?"))
    assert rows[0]["source_id"] == DS, rows[:3]


@pytest.mark.parametrize(
    ("question", "owner"),
    [
        ("COVID-19 test positivity nationally", "cdc_nrevss_positivity"),
        ("COVID-19 emergency department visits in Michigan", "cdc_nssp_ed_trajectories"),
        ("COVID-19 hospitalization rate", "cdc_respnet"),
        ("SARS-CoV-2 wastewater viral activity level", "cdc_nwss_wval"),
    ],
)
def test_a_covid_question_that_names_no_variant_is_not_taken(question: str, owner: str) -> None:
    """A share of sequenced virus counts no cases: a question about tests, visits, admissions or wastewater keeps
    going to the source that measures it, never to this one ahead of it."""
    reg = load_registry(ROOT)
    order = [r["source_id"] for r in _rows(tools.suggest_datasets(reg, question))]
    assert owner in order, order
    assert DS not in order or order.index(owner) < order.index(DS), order


def test_get_series_reads_each_period_from_the_newest_release(real: tuple[Registry, Engine, Path]) -> None:
    reg, eng, _ = real
    rows = _series(
        tools.get_series(reg, eng, condition="XFG variant", locations=["Region 5"], source_id=DS, fmt="json")
    )
    empiric = {r["year"]: r for r in rows if "empiric" in r["condition"]}
    # 2026-09-26 is in both releases: the newer one's figure, and the row says which release it is.
    assert empiric["2026-09-26"]["value"] == 0.32
    assert (empiric["2026-09-26"]["lower"], empiric["2026-09-26"]["upper"]) == (0.22, 0.43)
    assert "newest release that has this period (2026-11-20)" in empiric["2026-09-26"]["period_status"]
    assert empiric["2026-10-24"]["value"] == 0.25
    assert {r["location"] for r in rows} == {"Region 5"}


def test_nowcast_and_weighted_rows_are_their_own_series(real: tuple[Registry, Engine, Path]) -> None:
    reg, eng, _ = real
    rows = _series(
        tools.get_series(reg, eng, condition="XFG variant", locations=["5"], source_id=DS, fmt="json")
    )
    by_kind: dict[str, set[str]] = {}
    for r in rows:
        label = r["condition"]
        kind = "nowcast" if "Nowcast" in label else "empiric" if "unweighted empiric" in label else "weighted"
        kind += " weekly" if "1-week" in label else ""
        by_kind.setdefault(kind, set()).add(r["year"])
    assert by_kind == {
        "empiric": {"2026-04-11", "2026-08-29", "2026-09-26", "2026-10-24"},
        "nowcast": {"2026-04-11"},
        "weighted": {"2025-05-24"},
        "weighted weekly": {"2023-04-15"},
    }
    weighted = next(r for r in rows if r["year"] == "2025-05-24")
    # CDC's flag comes through, and the missing interval is said, never invented.
    assert weighted["flag"] == "1.0" and weighted["lower"] is None
    assert "the publisher gives no uncertainty interval for this row" in weighted["period_status"]


def test_the_nation_is_read_from_its_own_row(real: tuple[Registry, Engine, Path]) -> None:
    reg, eng, _ = real
    rows = _series(
        tools.get_series(
            reg, eng, condition="XFG variant", locations=["United States"], source_id=DS, fmt="json"
        )
    )
    assert [(r["location"], r["year"], r["value"]) for r in rows] == [("United States", "2026-10-24", 0.21)]


def test_a_state_is_not_read_as_its_region(real: tuple[Registry, Engine, Path]) -> None:
    reg, eng, _ = real
    out = tools.get_series(
        reg, eng, condition="XFG variant", locations=["Michigan"], source_id=DS, fmt="json"
    )
    assert isinstance(out, dict) and out.get("refused"), out


def test_a_question_without_variant_words_gets_no_series(real: tuple[Registry, Engine, Path]) -> None:
    """The series answer only a question about variants or sequencing (asked_with): a bare 'COVID-19' never reads
    a share of sequenced virus as if it measured the disease."""
    reg, eng, _ = real
    out = tools.get_series(reg, eng, condition="COVID-19", locations=["Region 5"], source_id=DS, fmt="json")
    assert isinstance(out, dict) and not out.get("rows"), out


def test_one_release_asked_for_is_read_as_it_is(real: tuple[Registry, Engine, Path]) -> None:
    """Filtering to one release, or grouping by it, picks nothing: the older release's figure is shown as is."""
    reg, eng, _ = real
    ds = reg.get(DS)
    pinned = {"model_type": "empiric", "period_length": "4_week", "variant": "XFG", "region": "5"}
    old = eng.query_metric(
        DS, "variant_share", filters={**pinned, "release": "2026-10-23"}, group_by=["week_ending"]
    )
    assert [r[1] for r in old["rows"]] == [0.30]
    each = eng.query_metric(DS, "variant_share", filters=pinned, group_by=["week_ending", "release"])
    assert sorted(r[2] for r in each["rows"]) == [0.25, 0.30, 0.32, 0.50, 0.60]
    newest = compile_metric(ds, "variant_share", filters=pinned, group_by=["week_ending"])
    assert "QUALIFY" in newest.sql and "release" in newest.columns
    assert "newest release that has its cell" in newest.method


def test_without_a_place_the_newest_release_is_still_per_period(real: tuple[Registry, Engine, Path]) -> None:
    reg, eng, _ = real
    out = eng.query_metric(
        DS,
        "variant_share",
        filters={"model_type": "empiric", "period_length": "4_week", "variant": "XFG", "region": "5"},
        group_by=["week_ending"],
    )
    rel = out["columns"].index("release")
    got = sorted((str(r[0]), r[1], str(r[rel])) for r in out["rows"])
    assert got == [
        ("2026-04-11", 0.50, "2026-11-20"),
        ("2026-08-29", 0.60, "2026-11-20"),
        ("2026-09-26", 0.32, "2026-11-20"),
        ("2026-10-24", 0.25, "2026-11-20"),
    ]


def test_a_variant_the_newest_release_no_longer_lists_is_a_gap_row_not_an_older_figure(
    real: tuple[Registry, Engine, Path],
) -> None:
    """The newest release is chosen per place and period over every variant, before the variant filter: PJ.2.1's
    2026-08-29 share from the older release is never shown, since the newer release counts it under another name.
    The period is still returned, with no figure and the reason (issue #606): a gap is data, never a silent drop."""
    reg, eng, _ = real
    rows = _series(
        tools.get_series(
            reg, eng, condition="PJ.2.1 variant", locations=["Region 5"], source_id=DS, fmt="json"
        )
    )
    assert [(r["year"], r["value"]) for r in rows] == [("2026-08-29", None), ("2026-10-24", 0.40)]
    gap = rows[0]["period_status"]
    assert gap.startswith(
        "not listed on its own in CDC's newest release for this period (2026-11-20), so there is no figure"
    )
    # Why CDC stopped listing it is the catalog's caveat, never generic code's words.
    assert "parent or Other" not in gap
    assert "0.05" not in gap
    out = eng.query_metric(
        DS,
        "variant_share",
        filters={"model_type": "empiric", "period_length": "4_week", "variant": "PJ.2.1", "region": "5"},
        group_by=["week_ending"],
    )
    cols = out["columns"]
    got = [dict(zip(cols, r, strict=True)) for r in out["rows"]]
    assert [(str(g["week_ending"]), g["variant_share"], g["not_listed"], str(g["release"])) for g in got] == [
        ("2026-08-29", None, True, "2026-11-20"),
        ("2026-10-24", 0.40, False, "2026-11-20"),
    ]
    assert got[0]["not_published"] is True
    assert "never read from an older release" in out["method"]
    assert "not_listed true" in out["method"]


def test_a_listed_variant_gets_no_gap_rows(real: tuple[Registry, Engine, Path]) -> None:
    """XFG is listed in the newest release for every period it has, so it gets no gap rows at all."""
    reg, eng, _ = real
    out = eng.query_metric(
        DS,
        "variant_share",
        filters={"model_type": "empiric", "period_length": "4_week", "variant": "XFG", "region": "5"},
        group_by=["week_ending"],
    )
    i = out["columns"].index("not_listed")
    assert [r[i] for r in out["rows"]] == [False, False, False, False]


PJ = {"model_type": "empiric", "period_length": "4_week", "variant": "PJ.2.1", "region": "5"}


def _by_name(out: dict[str, Any]) -> list[dict[str, Any]]:
    return [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]


@pytest.mark.parametrize(
    ("start", "end", "weeks"),
    [
        ("2026-08-01", "2026-12-31", ["2026-08-29", "2026-10-24"]),
        ("2026-09-01", "2026-12-31", ["2026-10-24"]),
        ("2026-08-29", "2026-08-29", ["2026-08-29"]),
    ],
)
def test_a_gap_row_keeps_to_the_period_asked(
    real: tuple[Registry, Engine, Path], start: str, end: str, weeks: list[str]
) -> None:
    """The gap query reads only the rows the main query reads (the period's bounds included), with its parameters
    bound in the same order: a period that leaves out 2026-08-29 gets no gap row for it."""
    _, eng, _ = real
    out = eng.query_metric(
        DS,
        "variant_share",
        filters=PJ,
        group_by=["week_ending"],
        period={"dimension": "week_ending", "start": start, "end": end},
    )
    got = _by_name(out)
    assert [str(g["week_ending"]) for g in got] == weeks
    assert [g["not_listed"] for g in got] == [str(g["week_ending"]) == "2026-08-29" for g in got]


def test_grouped_by_variant_there_are_no_gap_rows_and_the_method_says_so(
    real: tuple[Registry, Engine, Path],
) -> None:
    """Grouped by variant, or asked for two at once, no gap rows are made: the method says such a period has no
    row, and not_listed is still a column, false on every row."""
    _, eng, _ = real
    for filters, group_by in [
        ({**PJ, "variant": ["PJ.2.1", "XFG"]}, ["variant", "week_ending"]),
        ({k: v for k, v in PJ.items() if k != "variant"}, ["variant", "week_ending"]),
    ]:
        out = eng.query_metric(DS, "variant_share", filters=filters, group_by=group_by)
        got = _by_name(out)
        assert ("PJ.2.1", "2026-08-29") not in {(g["variant"], str(g["week_ending"])) for g in got}
        assert {g["not_listed"] for g in got} == {False}
        assert "has no row for that period" in out["method"]
        assert "not_listed true" not in out["method"]


def test_a_listed_variant_with_an_empty_share_is_not_published_not_a_gap(tmp_path: Path) -> None:
    """The newest release lists PJ.2.1 for 2026-08-29 but with no share: a not_published row, never a gap row."""
    reg = load_registry(ROOT)
    lake = tmp_path / "lake"
    lake.mkdir()
    records = [*RECORDS, _rec("5", "2026-08-29", "PJ.2.1", "", None, "1", "empiric", "4_week", "2026-11-20")]
    f = tmp_path / "p.ndjson"
    write_ndjson(f, records)
    build_snapshot(
        lake, reg.get(DS), [raw_fetch("https://data.cdc.gov/resource/jr58-6ysp.json", records)], [f]
    )
    out = Engine(registry=reg, lake=lake).query_metric(
        DS, "variant_share", filters=PJ, group_by=["week_ending"]
    )
    got = _by_name(out)
    assert [
        (str(g["week_ending"]), g["variant_share"], g["not_published"], g["not_listed"]) for g in got
    ] == [
        ("2026-08-29", None, True, False),
        ("2026-10-24", 0.40, False, False),
    ]


def test_the_analysis_tools_give_a_gap_row_its_own_reason(real: tuple[Registry, Engine, Path]) -> None:
    """get_rate (the publisher's figures) says why the 2026-08-29 PJ.2.1 row has no number in the same words as
    get_series, never 'suppressed or not published'."""
    reg, eng, _ = real
    out = published.get_rate(
        reg, eng, condition="PJ.2.1 variant", year=2026, locations=["Region 5"], fmt="json", source_id=DS
    )
    assert not isinstance(out, dict), out
    rows = [dict(zip(out.columns, r, strict=True)) for r in out.rows]
    gap = next(r for r in rows if r["value"] is None)
    assert gap["flags"] == (
        "no number: not listed on its own in CDC's newest release for this period (2026-11-20), so there is no "
        "figure (not zero)"
    )


def test_an_unpinned_kind_of_estimate_is_kept_not_picked(real: tuple[Registry, Engine, Path]) -> None:
    """A dimension the question neither pins nor groups by stays part of the cell: the Nowcast and the empiric
    estimate for 2026-04-11 are both kept, each on its own row with the breakdown that tells them apart (ADR 0018),
    rather than the newer one being picked without a word."""
    reg, eng, _ = real
    out = eng.query_metric(
        DS,
        "variant_share",
        filters={"period_length": "4_week", "variant": "XFG", "region": "5"},
        group_by=["week_ending"],
    )
    cols = out["columns"]
    kind = cols.index("breakdown_model_type")
    april = {(r[kind], r[1]) for r in out["rows"] if str(r[0]) == "2026-04-11"}
    assert april == {("empiric", 0.5), ("smoothed", 0.55)}
    assert "breakdown_release" not in cols  # the newest release is chosen per cell, in the release column


def test_without_any_grouping_older_periods_are_not_dropped(real: tuple[Registry, Engine, Path]) -> None:
    """With nothing grouped, the newest release is still chosen per period, so several periods are several figures,
    each on its own row with its period beside it, never cut down to the overall newest release's period."""
    reg, eng, _ = real
    out = eng.query_metric(
        DS,
        "variant_share",
        filters={"model_type": "empiric", "period_length": "4_week", "variant": "XFG", "region": "5"},
    )
    week = out["columns"].index("breakdown_week_ending")
    assert sorted((str(r[week]), r[0]) for r in out["rows"]) == [
        ("2026-04-11", 0.5),
        ("2026-08-29", 0.6),
        ("2026-09-26", 0.32),
        ("2026-10-24", 0.25),
    ]


def test_worked_out_answers_say_periods_may_come_from_different_releases(
    real: tuple[Registry, Engine, Path],
) -> None:
    reg, eng, _ = real
    notes = published._source_notes(eng, [reg.get(DS)])
    assert any("periods can come from different releases" in n for n in notes), notes


def test_two_releases_asked_together_read_the_newest(real: tuple[Registry, Engine, Path]) -> None:
    """A list of releases doesn't hold the release to one value, so each period is read from the newest release in
    the list. With no grouping at all, several published figures come back one row each, never as one."""
    reg, eng, _ = real
    pinned = {"model_type": "empiric", "period_length": "4_week", "variant": "XFG", "region": "5"}
    out = eng.query_metric(
        DS,
        "variant_share",
        filters={**pinned, "release": ["2026-10-23", "2026-11-20"]},
        group_by=["week_ending"],
    )
    assert sorted(r[1] for r in out["rows"]) == [0.25, 0.32, 0.50, 0.60]
    # With no grouping at all, each published figure is its own row, told apart by its breakdown (ADR 0018).
    every = eng.query_metric(DS, "variant_share", filters={"model_type": "empiric", "region": "5"})
    assert len(every["rows"]) > 1
    assert {"breakdown_week_ending", "breakdown_variant"} <= set(every["columns"])


# CDC's Nowcast rows with the variant label NA (34 on data.cdc.gov, read 2026-12-20): a share of 0, an interval of 0
# to 0 and the flag text NULL. The values below are made up in that shape; what NA means is not stated by CDC.
NA_RECORDS = [
    _rec("USA", "2025-12-20", "NA", "0.0", ("0.0", "0.0"), "NULL", "smoothed", "4_week", "2025-12-19"),
    _rec("5", "2024-10-12", "NA", "0.0", ("0.0", "0.0"), "NULL", "smoothed", "biweekly", "2024-10-25"),
]


@pytest.fixture
def with_na(tmp_path: Path) -> tuple[Registry, Engine, Path]:
    reg = load_registry(ROOT)
    lake = tmp_path / "lake"
    lake.mkdir()
    records = [*RECORDS, *NA_RECORDS]
    f = tmp_path / "p.ndjson"
    write_ndjson(f, records)
    build_snapshot(
        lake, reg.get(DS), [raw_fetch("https://data.cdc.gov/resource/jr58-6ysp.json", records)], [f]
    )
    return reg, Engine(registry=reg, lake=lake), lake


def test_na_variant_rows_are_kept_as_sent_and_validate_passes_them(
    with_na: tuple[Registry, Engine, Path],
) -> None:
    """The release check that failed on 16 Dec 2026 ('condition labels the catalog doesn't list: NA') passes: the
    catalog lists NA exactly as CDC writes it, and every NA row stays in the copy with its share, interval and flag,
    never dropped, nulled or renamed (hard rules 2 and 15)."""
    reg, eng, lake = with_na
    assert "NA" in reg.get(DS).condition_labels
    assert tools.unlisted_condition_labels(reg, eng)[DS] == []
    out = eng.query_sql(
        f"SELECT region, variant, share, share_lower, share_upper, reliability_flag, model_type FROM {DS} "
        "WHERE variant = 'NA' ORDER BY region"
    )
    assert out["rows"] == [
        ["5", "NA", 0.0, 0.0, 0.0, "NULL", "smoothed"],
        ["USA", "NA", 0.0, 0.0, 0.0, "NULL", "smoothed"],
    ]
    [raw] = (lake / "raw_records" / DS).glob("*.ndjson")
    kept = [json.loads(line) for line in raw.read_text(encoding="utf-8").splitlines()]
    assert sum(r["variant"] == "NA" for r in kept) == len(NA_RECORDS)


def test_na_variant_is_served_under_its_own_label_with_its_open_meaning(
    with_na: tuple[Registry, Engine, Path],
) -> None:
    """Asked for, an NA row comes back under CDC's own label with its flag, and the answer says CDC doesn't define
    NA: the label is never read as a named lineage or as Other (hard rule 1: no meaning is guessed)."""
    reg, eng, _ = with_na
    out = tools.get_series(
        reg, eng, condition="NA variant", locations=["United States"], source_id=DS, fmt="json"
    )
    [row] = _series(out)
    assert (row["year"], row["value"], row["lower"], row["upper"], row["flag"]) == (
        "2025-12-20",
        0.0,
        0.0,
        0.0,
        "NULL",
    )
    assert row["condition"].startswith("SARS-CoV-2 variant NA: CDC Nowcast")
    assert isinstance(out, dict)
    [why] = [n for n in out["notes"] if "what NA means" in n]
    assert "CDC doesn't say what NA means" in why and "not yet confirmed" in why
    assert any("NA variant" in q for q in reg.get(DS).contract.open_questions)


COLS = (
    "region VARCHAR, week_ending DATE, variant VARCHAR, model_type VARCHAR, time_interval VARCHAR, "
    "release_date DATE, share DOUBLE, share_lower DOUBLE, share_upper DOUBLE, reliability_flag VARCHAR"
)
GOOD = [
    ("5", "2026-10-24", "XFG", "empiric", "4_week", "2026-11-20", 0.25, 0.15, 0.38, "1.0"),
    ("USA", "2026-10-24", "XFG", "empiric", "4_week", "2026-11-20", 0.21, 0.18, 0.24, "0"),
    ("5", "2026-04-11", "XFG", "smoothed", "4_week", "2026-04-10", 0.55, 0.40, 0.70, "NULL"),
    ("5", "2025-05-24", "XFG", "weighted", "biweekly", "2025-06-20", 0.01, None, None, "1"),
    # CDC's NA label as first read (2026-12-20): a Nowcast row with a share of 0 and an interval of 0 to 0.
    ("USA", "2025-12-20", "NA", "smoothed", "4_week", "2025-12-19", 0.0, 0.0, 0.0, "NULL"),
]


@pytest.mark.parametrize(
    ("bad", "rule", "status"),
    [
        (("5", "2026-10-24", "XFG", "empiric", "4_week", "2026-11-20", 0.3, 0.2, 0.4, "1"), "one_row_per_cell", "fail"),
        (("5", "2026-10-23", "JN.1", "empiric", "4_week", "2026-11-20", 0.1, 0.0, 0.2, "1"), "period_ends_on_a_saturday", "warn"),
        (("11", "2026-10-24", "JN.1", "empiric", "4_week", "2026-11-20", 0.1, 0.0, 0.2, "1"), "places_known", "warn"),
        (("5", "2026-10-24", "JN.1", "unweighted", "4_week", "2026-11-20", 0.1, 0.0, 0.2, "1"), "model_types_known", "warn"),
        (("5", "2026-10-24", "JN.1", "empiric", "8_week", "2026-11-20", 0.1, 0.0, 0.2, "1"), "period_lengths_known", "warn"),
        (("5", "2026-10-24", "JN.1", "empiric", "4_week", "2026-11-20", 25.0, 20.0, 30.0, "1"), "shares_between_0_and_1", "warn"),
        (("5", "2026-10-24", "JN.1", "empiric", "4_week", "2026-11-20", -0.01, None, None, "1"), "shares_between_0_and_1", "warn"),
        (("5", "2026-10-24", "JN.1", "empiric", "4_week", "2026-11-20", 0.5, 0.1, 0.2, "1"), "interval_holds_the_share", "warn"),
        (("5", "2026-10-24", "JN.1", "empiric", "4_week", "2026-11-20", 0.1, 0.05, None, "1"), "intervals_come_in_pairs", "warn"),
        (("USA", "2026-01-17", "NA", "smoothed", "4_week", "2026-01-16", 0.4, 0.3, 0.5, "NULL"), "na_variant_rows_as_first_read", "warn"),
        (("USA", "2026-10-24", "NA", "empiric", "4_week", "2026-11-20", 0.0, 0.0, 0.0, "0"), "na_variant_rows_as_first_read", "warn"),
        (("5", "2026-01-17", "NA", "smoothed", "4_week", "2026-01-16", 0.0, None, None, "NULL"), "na_variant_rows_as_first_read", "warn"),
    ],
)  # fmt: skip
def test_each_contract_rule_catches_the_case_it_names(bad: tuple[Any, ...], rule: str, status: str) -> None:
    """Each rule is shown failing on its own bad case, and passing on good rows, not only ever passing."""
    con = duckdb.connect()
    con.execute(f"CREATE TABLE t ({COLS})")
    rules = quality.rules_for(load_registry(ROOT).get(DS).contract)
    con.executemany("INSERT INTO t VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", GOOD)
    good = quality.run_rules(con, "t", rules)
    assert not good.rule_errors and {r["status"] for r in good.results} == {"pass"}, good.results
    con.execute("INSERT INTO t VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", list(bad))
    report = quality.run_rules(con, "t", rules)
    assert not report.rule_errors
    assert {r["test"]: r["status"] for r in report.results}[rule] == status


def test_known_publisher_quirks_pass_and_one_more_warns() -> None:
    """CDC's float noise around 0 (-2.22e-16) and its three 0-to-0 intervals around a share pass, so a warning
    means something changed; a fourth 0-to-0 interval warns."""
    con = duckdb.connect()
    con.execute(f"CREATE TABLE t ({COLS})")
    rules = quality.rules_for(load_registry(ROOT).get(DS).contract)
    quirks = [
        ("5", "2025-05-24", "JN.1", "weighted", "biweekly", "2025-06-20", -2.22e-16, None, None, "1"),
        *[(str(r), "2021-07-03", "Other", "smoothed", "biweekly", "2021-07-13", 0.1, 0.0, 0.0, "NULL") for r in (7, 8, 9)],
    ]  # fmt: skip
    con.executemany("INSERT INTO t VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", [*GOOD, *quirks])
    report = quality.run_rules(con, "t", rules)
    assert {r["status"] for r in report.results} == {"pass"}, report.results
    con.execute(
        "INSERT INTO t VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ["10", "2021-07-03", "Other", "smoothed", "biweekly", "2021-07-13", 0.1, 0.0, 0.0, "NULL"],
    )
    report = quality.run_rules(con, "t", rules)
    assert {r["test"]: r["status"] for r in report.results}["zero_intervals_around_a_share"] == "warn"


def test_no_share_at_all_fails_the_load() -> None:
    con = duckdb.connect()
    con.execute(f"CREATE TABLE t ({COLS})")
    con.executemany(
        "INSERT INTO t VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [(*g[:6], None, None, None, g[9]) for g in GOOD],
    )
    report = quality.run_rules(con, "t", quality.rules_for(load_registry(ROOT).get(DS).contract))
    assert {r["test"]: r["status"] for r in report.results}["shares_present"] == "fail"
