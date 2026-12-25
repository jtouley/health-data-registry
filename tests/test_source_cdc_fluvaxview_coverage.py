"""cdc_fluvaxview_coverage (FluVaxView influenza vaccination coverage, data.cdc.gov vh55-3he6) through the catalog.

Synthetic records only (hard rule 5): the values below are made up; the field names, labels and codes are CDC's.
"""

from __future__ import annotations

import csv
import io
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import tools
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, load_registry
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import raw_fetch

ROOT = Path(__file__).resolve().parents[1]
DS = "cdc_fluvaxview_coverage"
SEASONAL = "Seasonal Influenza"


def _row(
    place: str,
    fips: str,
    season: str,
    month: str,
    group: str,
    est: str,
    ci: str | None,
    *,
    place_type: str = "States/Local Areas",
    group_type: str = "Age",
    vaccine: str = SEASONAL,
    n: str | None = "800",
) -> dict[str, str]:
    row = {
        "vaccine": vaccine,
        "geography_type": place_type,
        "geography": place,
        "fips": fips,
        "year_season": season,
        "month": month,
        "dimension_type": group_type,
        "dimension": group,
        "coverage_estimate": est,
    }
    if ci is not None:
        row["_95_ci"] = ci
    return row if n is None else {**row, "population_sample_size": n}


RECORDS = [
    _row("Michigan", "26", "2023-24", "5", ">=6 Months", "44.0", "42.4 to 45.6"),
    _row("Michigan", "26", "2024-25", "5", ">=6 Months", "42.0", "40.4 to 43.6"),
    _row("Michigan", "26", "2024-25", "12", ">=6 Months", "36.3", "34.9 to 37.7"),
    _row("Michigan", "26", "2024-25", "7", ">=6 Months", "NR †", "NR †"),
    _row("Michigan", "26", "2024-25", "5", "6 Months - 17 Years", "40.1", "36.0 to 44.2"),
    _row("Michigan", "26", "2024-25", "5", ">=18 Years", "42.5", "40.8 to 44.2"),
    _row("Michigan", "26", "2024-25", "5", "Asian, Non-Hispanic", "22.5", "10.0 to 35.0 ‡",
         group_type="Race and Ethnicity", n="60"),
    _row("Michigan", "26", "2024-25", "1", "Pharmacy/Store", "30.0", "27.0 to 33.0", group_type=">=18 Years"),
    _row("Guam", "66", "2024-25", "5", ">=6 Months", "NA", None, n=None),
    _row("United States", "100", "2024-25", "5", ">=6 Months", "45.3", "45.0 to 45.6",
         place_type="HHS Regions/National", n="300000"),
    # A county called Michigan does not exist, but a county may share a state's name (Washington): county rows are
    # survey years and never answer a state's season.
    _row("Washington", "53", "2024-25", "5", ">=6 Months", "41.0", "39.0 to 43.0"),
    _row("Washington", "17189", "2018", "1", ">=18 Years", "38.0", "36.5 to 39.5", place_type="Counties", n=None),
    _row("Michigan", "26", "2009-10", "5", ">=6 Months", "25.0", "23.0 to 27.0",
         vaccine="Influenza A (H1N1) 2009 Monovalent"),
]  # fmt: skip


@pytest.fixture
def real(tmp_path: Path) -> tuple[Registry, Engine, Path]:
    reg = load_registry(ROOT)
    lake = tmp_path / "lake"
    lake.mkdir()
    f = tmp_path / "p.ndjson"
    write_ndjson(f, RECORDS)
    build_snapshot(
        lake, reg.get(DS), [raw_fetch("https://data.cdc.gov/resource/vh55-3he6.json", RECORDS)], [f]
    )
    return reg, Engine(registry=reg, lake=lake), lake


def _rows(out: Any) -> list[dict[str, str]]:
    text = out if isinstance(out, str) else out.render("csv")
    return list(csv.DictReader(line for line in io.StringIO(text) if not line.startswith("#")))


def _series(eng: Engine, reg: Registry, condition: str, **kw: Any) -> list[dict[str, Any]]:
    out = tools.get_series(reg, eng, condition=condition, source_id=DS, fmt="json", **kw)
    assert isinstance(out, dict) and "rows" in out, out
    return [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]


def test_a_flu_vaccination_question_routes_here() -> None:
    rows = _rows(tools.suggest_datasets(load_registry(ROOT), "flu vaccination coverage in Michigan"))
    row = next(r for r in rows if r["source_id"] == DS)
    # It fits on condition and measure; whether it covers Michigan stays unknown until its places are declared
    # (#223), so it is never a "no".
    assert row["can_answer"] == "unknown", row
    assert row["why"].startswith("this source doesn't declare which places it covers yet"), row


@pytest.mark.parametrize(
    "asked", ["influenza vaccination", "influenza vaccination coverage", "flu vaccination"]
)
def test_plain_vaccination_words_read_the_seasonal_vaccine(asked: str) -> None:
    found = tools.series_for(load_registry(ROOT), asked, None, DS)
    assert found
    assert {s.filters.get("vaccine") for _, s in found} == {SEASONAL}


def test_a_plain_influenza_question_never_gets_a_coverage_percent() -> None:
    # Unpinned, a bare disease name never reaches the coverage series. Pinned to this source, it gets only the
    # gated series, labelled by what the figure is and is not (main's decision of 9 Dec 2026, #424).
    reg = load_registry(ROOT)
    for name in ("influenza", SEASONAL):
        assert all(ds.id != DS for ds, _ in tools.series_for(reg, name))
        pinned = tools.series_for(reg, name, None, DS)
        assert all(s.asked_with for _, s in pinned)
        assert all(reg.get(DS).meaning(s) is not None for _, s in pinned)


def test_series_read_the_end_of_season_estimate_by_state_and_season(
    real: tuple[Registry, Engine, Path],
) -> None:
    reg, eng, _ = real
    got = _series(eng, reg, "flu vaccination", locations=["Michigan"])
    by = {(r["condition"], r["year"]): r["value"] for r in got}
    everyone = next(c for c, _ in by if "everyone" in c)
    children = next(c for c, _ in by if "children" in c)
    adults = next(c for c, _ in by if "adults 18" in c)
    # Through May (month 5) only: December's 36.3 and July's code are other months of the same season.
    assert by[(everyone, "2023-24")] == 44.0
    assert by[(everyone, "2024-25")] == 42.0
    assert by[(children, "2024-25")] == 40.1
    assert by[(adults, "2024-25")] == 42.5
    assert {r["measure"] for r in got} == {"percent"}
    assert all(r["lower"] is None and r["upper"] is None for r in got)


def test_a_county_never_answers_for_a_state_of_the_same_name(real: tuple[Registry, Engine, Path]) -> None:
    reg, eng, _ = real
    got = _series(eng, reg, "influenza vaccination", locations=["Washington"])
    assert [(r["year"], r["value"]) for r in got] == [("2024-25", 41.0)]


def test_a_code_in_place_of_an_estimate_comes_back_as_no_value_with_the_code(
    real: tuple[Registry, Engine, Path],
) -> None:
    _, eng, _ = real
    out = eng.query_metric(
        DS,
        "flu_vaccination_coverage",
        filters={"place": "Michigan", "season": "2024-25", "group": ">=6 Months", "vaccine": SEASONAL},
        group_by=["through_month"],
    )
    assert "sum(" not in out["sql"]
    at = {c: i for i, c in enumerate(out["columns"])}
    got = {r[at["through_month"]]: (r[at["flu_vaccination_coverage"]], r[at["flag"]]) for r in out["rows"]}
    assert got == {5: (42.0, None), 12: (36.3, None), 7: (None, "NR †")}


def test_place_of_vaccination_rows_stay_out_of_coverage(real: tuple[Registry, Engine, Path]) -> None:
    _, eng, _ = real
    out = eng.query_metric(
        DS, "flu_vaccination_coverage", group_by=["place_code", "season", "through_month", "group", "vaccine"]
    )
    at = {c: i for i, c in enumerate(out["columns"])}
    groups = {r[at["group"]] for r in out["rows"]}
    assert "Pharmacy/Store" not in groups and ">=18 Years" in groups
    # The county row (place type Counties) is left out too: only the state's adults row is there.
    assert {r[at["place_code"]] for r in out["rows"]} == {"26", "66", "100", "53"}
    pharm = eng.query_metric(DS, "place_of_vaccination_percent", group_by=["place", "season", "group"])
    assert [r[:3] for r in pharm["rows"]] == [["Michigan", "2024-25", "Pharmacy/Store"]]


def test_the_interval_is_kept_as_cdc_wrote_it(real: tuple[Registry, Engine, Path]) -> None:
    _, eng, _ = real
    out = tools.query_sql(
        eng,
        f"SELECT dimension, ci_95, sample_size FROM {DS} WHERE dimension = 'Asian, Non-Hispanic'",
        fmt="json",
    )
    assert isinstance(out, dict), out
    assert [list(r) for r in out["rows"]] == [["Asian, Non-Hispanic", "10.0 to 35.0 ‡", 60]]


def test_the_interval_warning_returns_only_cells_out_of_order_or_not_around_the_estimate() -> None:
    import duckdb

    text = (
        ROOT / "transform" / "tests" / "fct_cdc_fluvaxview_coverage_intervals_bracket_the_estimate.sql"
    ).read_text(encoding="utf-8")
    assert "{{ config(severity='warn') }}" in text
    sql = text.replace("{{ config(severity='warn') }}", "").replace(
        "{{ ref('fct_cdc_fluvaxview_coverage') }}", "fact"
    )
    con = duckdb.connect()
    con.execute(
        "create table fact (vaccine text, fips text, season text, through_month int, dimension_type text, "
        "dimension text, coverage_estimate double, ci_95 text, ci_lower double, ci_upper double)"
    )
    cells = [
        ("around", 40.0, 30.0, 50.0),
        ("on an end", 30.0, 30.0, 50.0),
        ("below zero end", 0.7, -0.2, 1.6),
        ("no interval", 40.0, None, None),
        ("out of order", None, 50.0, 30.0),
        ("estimate below", 20.0, 30.0, 50.0),
        ("estimate above", 60.0, 30.0, 50.0),
    ]
    for name, estimate, lower, upper in cells:
        con.execute(
            "insert into fact values ('v', '26', '2024-25', 5, 'Age', ?, ?, '', ?, ?)",
            [name, estimate, lower, upper],
        )
    assert {row[5] for row in con.execute(sql).fetchall()} == {
        "out of order",
        "estimate below",
        "estimate above",
    }
