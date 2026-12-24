"""cdc_arbonet_wnv (ArboNET West Nile virus cases by state of residence and year, www.cdc.gov) through the real catalog.

Synthetic records only (hard rule 5): the counts below are made up; the field names and labels are the publisher's.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import duckdb
import pytest

from health_data_registry import analysis, quality, tools
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, load_registry
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import raw_fetch
from tests.smoke.fixtures import CENSUS, CENSUS_URL

ROOT = Path(__file__).resolve().parents[1]
DS = "cdc_arbonet_wnv"
URL = "https://www.cdc.gov/wcms/vizdata/live/ncezid_dvbd/WNV/wnv_hum_historic%20-%20Historic%20Sta.csv"
ALL, NEURO = "All disease cases", "Neuroinvasive disease cases"


def _row(kind: str, year: str, state: str, cases: str) -> dict[str, str]:
    return {"Type": kind, "Year": year, "State": state, "Reported Cases": cases, "Legend categories": "7 to 16",
            "document_url": URL, "document_sha256": "1" * 64, "document_retrieved_at": "2026-12-11T00:00:00+00:00"}  # fmt: skip


MI = {
    "2021": ("30", "20"),
    "2022": ("12", "10"),
    "2023": ("25", "21"),
    "2024": ("40", "30"),
    "2025": ("60", "50"),
}
RECORDS = [
    *(_row(ALL, y, "MI", a) for y, (a, _n) in MI.items()),
    *(_row(NEURO, y, "MI", n) for y, (_a, n) in MI.items()),
    _row(ALL, "2021-2025", "MI", "167"),
    _row(NEURO, "2021-2025", "MI", "131"),
    _row(ALL, "2025", "OH", "9"),
    _row(NEURO, "2025", "OH", "7"),
]
# A synthetic Census denominator: one Michigan row a year.
POP = [{"SUMLEV": "040", "REGION": "2", "DIVISION": "3", "STATE": "26", "COUNTY": "000", "STNAME": "Michigan",
        "CTYNAME": "Michigan", "YEAR": str(y), "POPESTIMATE": "1000000"} for y in range(2021, 2026)]  # fmt: skip


@pytest.fixture
def real(tmp_path: Path) -> tuple[Registry, Engine]:
    reg = load_registry(ROOT)
    lake = tmp_path / "lake"
    lake.mkdir()
    f = tmp_path / "w.ndjson"
    write_ndjson(f, RECORDS)
    build_snapshot(lake, reg.get(DS), [raw_fetch(URL, RECORDS)], [f])
    p = tmp_path / "pop.ndjson"
    write_ndjson(p, POP)
    build_snapshot(lake, reg.get(CENSUS), [raw_fetch(CENSUS_URL, POP)], [p])
    return reg, Engine(registry=reg, lake=lake, hub=None, fetch_at_run_time=False)


def _table(out: Any) -> list[dict[str, Any]]:
    assert isinstance(out, dict) and "rows" in out, out
    return [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]


def _neuro_series() -> Any:
    ds = load_registry(ROOT).get(DS)
    return ds, next(s for s in ds.semantic.series if s.filters == {"type_of_case": NEURO})


def test_neuroinvasive_disease_is_its_own_series() -> None:
    reg = load_registry(ROOT)
    found = tools.series_for(reg, "West Nile virus neuroinvasive disease", None, DS)
    assert [s.filters for _d, s in found] == [{"type_of_case": NEURO}]
    both = tools.series_for(reg, "West Nile virus", None, DS)
    assert sorted(s.filters["type_of_case"] for _d, s in both) == [ALL, NEURO]


@pytest.mark.parametrize(
    "asked",
    [
        "Neuroinvasive West Nile virus disease",
        "West Nile virus neuroinvasive disease",
        "neuroinvasive West Nile",
    ],
)
def test_a_neuroinvasive_wording_reads_only_the_neuroinvasive_series(asked: str) -> None:
    """Every common wording of neuroinvasive disease names that series alone, never the all-cases series beside it
    (an alias to the dataset's one label would return both)."""
    reg = load_registry(ROOT)
    for source_id in (DS, None):
        found = [s for d, s in tools.series_for(reg, asked, None, source_id) if d.id == DS]
        assert [s.filters for s in found] == [{"type_of_case": NEURO}], (asked, source_id)


def test_a_neuroinvasive_wording_compares_years(real: tuple[Registry, Engine]) -> None:
    reg, eng = real
    out = analysis.compare_rates(reg, eng, condition="Neuroinvasive West Nile virus disease", location="Michigan",
                                 year=2025, other_year=2024, fmt="json")  # fmt: skip
    assert isinstance(out, dict) and "rows" in out and "refused" not in out, out


def test_the_physicians_question_reads_each_year_for_michigan(real: tuple[Registry, Engine]) -> None:
    """'How many neuroinvasive West Nile cases did Michigan have each year?': one published count per year."""
    reg, eng = real
    rows = _table(tools.get_series(reg, eng, condition="West Nile virus neuroinvasive disease",
                                   locations=["Michigan"], source_id=DS, fmt="json"))  # fmt: skip
    assert {(str(r["year"]), r["value"]) for r in rows} == {(y, int(n)) for y, (_a, n) in MI.items()}


def test_the_cumulative_row_is_a_total_and_never_a_year(real: tuple[Registry, Engine]) -> None:
    reg, eng = real
    ds, s = _neuro_series()
    got, unmatched = analysis.read_series(eng, ds, s, ["Michigan"], None, None)
    assert unmatched == []
    assert sorted(o.year for o in got) == [2021, 2022, 2023, 2024, 2025]
    assert ds.contract.total_rows == "year LIKE '%-%'"


def test_rate_trend_and_comparison_answer_for_a_state(real: tuple[Registry, Engine]) -> None:
    reg, eng = real
    cond = "West Nile virus neuroinvasive disease"
    rate = _table(analysis.get_rate(reg, eng, condition=cond, year=2025, locations=["Michigan"], source_id=DS,
                                    fmt="json"))  # fmt: skip
    assert rate and rate[0]["cases"] == 50 and rate[0]["population"] == 1000000, rate
    trend = analysis.get_trend(reg, eng, condition=cond, location="Michigan", fit_on="counts", source_id=DS,
                               fmt="json")  # fmt: skip
    assert isinstance(trend, dict) and "rows" in trend and "refused" not in trend, trend
    both = analysis.compare_rates(reg, eng, condition=cond, location="Michigan", year=2025, other_year=2024,
                                  source_id=DS, fmt="json")  # fmt: skip
    assert isinstance(both, dict) and "rows" in both and "refused" not in both, both


ALL_CASES = "West Nile virus disease, all reported cases"


def test_all_cases_comparisons_carry_cdc_advice_and_the_neuroinvasive_figure(
    real: tuple[Registry, Engine],
) -> None:
    """#623: CDC says all-cases counts are not for comparing places or years. The figure stays; the advice and
    the neuroinvasive figure go beside it."""
    reg, eng = real
    rate = analysis.get_rate(
        reg, eng, condition=ALL_CASES, year=2025, locations=["Michigan"], source_id=DS, fmt="json"
    )
    assert isinstance(rate, dict) and "rows" in rate, rate
    labels = {r["condition"] for r in _table(rate)}
    assert any("all reported cases" in str(x) for x in labels)
    assert any("Neuroinvasive" in str(x) for x in labels)
    said = " ".join(rate["notes"])
    assert "should not be used to make comparisons" in said
    (advice,) = [n for n in rate["notes"] if "should not be used to make comparisons" in n]
    assert advice.startswith(
        "CDC advises against comparing places or years, or reading a trend with the figures of "
    )
    assert "https://" not in advice and "semantic" not in advice and DS not in advice
    trend = analysis.get_trend(
        reg, eng, condition=ALL_CASES, location="Michigan", fit_on="counts", source_id=DS, fmt="json"
    )
    assert isinstance(trend, dict) and "rows" in trend, trend
    trend_labels = {str(r[1]) for r in trend["rows"]}
    assert any("all reported cases" in x for x in trend_labels)
    assert any("Neuroinvasive" in x for x in trend_labels)
    assert "should not be used to make comparisons" in " ".join(trend["notes"])
    compared = analysis.compare_rates(
        reg,
        eng,
        condition=ALL_CASES,
        location="Michigan",
        year=2025,
        other_year=2024,
        source_id=DS,
        fmt="json",
    )
    assert isinstance(compared, dict) and "rows" in compared, compared
    beside = " ".join(str(c) for row in compared["rows"] for c in row)
    assert "Neuroinvasive" in beside
    assert "should not be used to make comparisons" in " ".join(compared["notes"])
    neuro = analysis.get_trend(
        reg,
        eng,
        condition="West Nile virus neuroinvasive disease",
        location="Michigan",
        fit_on="counts",
        source_id=DS,
        fmt="json",
    )
    assert isinstance(neuro, dict)
    assert "should not be used to make comparisons" not in " ".join(neuro["notes"])


def test_the_physicians_question_routes_here_first() -> None:
    q = "How many neuroinvasive West Nile cases did Michigan have each year?"
    rows = tools.suggest_datasets(load_registry(ROOT), q, fmt="json")
    assert isinstance(rows, dict)
    ids = [r[0] for r in rows["rows"]]
    assert DS in ids, rows["rows"][:3]
    # Annual NNDSS tables now declare their places, so a yearly question can lead with them.
    assert ids[0] in {DS, "cdc_nndss_annual_tables", "cdc_nndss_weekly"}, rows["rows"][:3]


_COLS = {"type": "VARCHAR", "year": "VARCHAR", "state": "VARCHAR", "reported_cases": "BIGINT"}


def _status(rows: list[tuple[str, str, str, int]], rule_id: str) -> str:
    rules = [r for r in quality.rules_for(load_registry(ROOT).get(DS).contract) if r.id == rule_id]
    assert len(rules) == 1, rule_id
    con = duckdb.connect()
    con.execute(f"CREATE TABLE t ({', '.join(f'{c} {t}' for c, t in _COLS.items())})")
    for r in rows:
        con.execute("INSERT INTO t VALUES (?, ?, ?, ?)", list(r))
    return str(quality.run_rules(con, "t", rules).results[0]["status"])


def test_neuroinvasive_above_all_cases_fails() -> None:
    rule = "neuroinvasive_not_above_all_cases"
    assert _status([(ALL, "2025", "MI", 5), (NEURO, "2025", "MI", 5)], rule) == "pass"
    assert _status([(ALL, "2025", "MI", 4), (NEURO, "2025", "MI", 5)], rule) == "fail"
    assert _status([(NEURO, "2025", "MI", 5)], rule) == "pass"  # the warning below watches a lone row


def test_a_neuroinvasive_row_alone_warns() -> None:
    rule = "neuroinvasive_row_has_an_all_cases_row"
    assert _status([(ALL, "2025", "MI", 5), (NEURO, "2025", "MI", 5)], rule) == "pass"
    assert _status([(ALL, "2025", "MI", 5)], rule) == "pass"
    assert _status([(NEURO, "2025", "MI", 5)], rule) == "warn"


def test_a_type_cdc_does_not_publish_fails() -> None:
    rule = "type_is_a_published_type"
    assert _status([(ALL, "2025", "MI", 5), (NEURO, "2025", "MI", 5)], rule) == "pass"
    assert _status([("Neuroinvasive cases", "2025", "MI", 5)], rule) == "fail"


def test_a_cumulative_row_that_is_not_its_years_warns() -> None:
    rule = "cumulative_rows_equal_their_years"
    good = [(ALL, "2024", "MI", 2), (ALL, "2025", "MI", 3), (ALL, "2024-2025", "MI", 5)]
    assert _status(good, rule) == "pass"
    assert _status([*good[:2], (ALL, "2024-2025", "MI", 6)], rule) == "warn"


def test_a_year_that_is_neither_a_year_nor_the_period_fails() -> None:
    rule = "year_is_a_year_or_the_period"
    assert _status([(ALL, "2025", "MI", 1), (ALL, "1999-2025", "MI", 1)], rule) == "pass"
    assert _status([(ALL, "2025*", "MI", 1)], rule) == "fail"


def test_a_repeated_type_year_and_state_warns() -> None:
    row = (ALL, "2025", "MI", 1)
    assert _status([row], "one_row_per_type_year_state") == "pass"
    assert _status([row, row], "one_row_per_type_year_state") == "warn"
