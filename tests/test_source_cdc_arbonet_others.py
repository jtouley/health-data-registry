"""The ArboNET state-by-year sources beside West Nile (#561): Powassan, eastern equine encephalitis, La Crosse,
St. Louis encephalitis and Jamestown Canyon virus disease, each its own file on www.cdc.gov, through the real catalog.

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
ALL, NEURO = "All disease cases", "Neuroinvasive disease cases"
# Each source, its one condition label, and a state its file has rows for (read 2026-12-11).
SOURCES = [
    ("cdc_arbonet_pow", "Powassan virus disease", "New York", "NY", "36"),
    ("cdc_arbonet_eee", "Eastern equine encephalitis virus disease", "Michigan", "MI", "26"),
    ("cdc_arbonet_lac", "La Crosse virus disease", "Michigan", "MI", "26"),
    ("cdc_arbonet_sle", "St. Louis encephalitis virus disease", "Michigan", "MI", "26"),
    ("cdc_arbonet_jcv", "Jamestown Canyon virus disease", "Michigan", "MI", "26"),
]
IDS = [s[0] for s in SOURCES]
YEARS = {"2023": ("3", "2"), "2024": ("5", "4"), "2025": ("7", "6")}


def _row(kind: str, year: str, state: str, cases: str) -> dict[str, str]:
    return {"Type": kind, "Year": year, "State": state, "Reported Cases": cases, "Legend categories": "4 to 6",
            "document_url": "https://www.cdc.gov/x.csv", "document_sha256": "1" * 64,
            "document_retrieved_at": "2026-12-11T00:00:00+00:00"}  # fmt: skip


def _records(postal: str) -> list[dict[str, str]]:
    return [
        *(_row(ALL, y, postal, a) for y, (a, _n) in YEARS.items()),
        *(_row(NEURO, y, postal, n) for y, (_a, n) in YEARS.items()),
        _row(ALL, "2023-2025", postal, "15"),
        _row(NEURO, "2023-2025", postal, "12"),
    ]


@pytest.fixture(params=SOURCES, ids=IDS)
def real(request: pytest.FixtureRequest, tmp_path: Path) -> tuple[Registry, Engine, tuple[str, ...]]:
    ds_id, _label, state, postal, fips = request.param
    reg = load_registry(ROOT)
    lake = tmp_path / "lake"
    lake.mkdir()
    recs = _records(postal)
    f = tmp_path / "a.ndjson"
    write_ndjson(f, recs)
    build_snapshot(lake, reg.get(ds_id), [raw_fetch("https://www.cdc.gov/x.csv", recs)], [f])
    pop = [{"SUMLEV": "040", "REGION": "1", "DIVISION": "2", "STATE": fips, "COUNTY": "000", "STNAME": state,
            "CTYNAME": state, "YEAR": str(y), "POPESTIMATE": "1000000"} for y in range(2023, 2026)]  # fmt: skip
    p = tmp_path / "pop.ndjson"
    write_ndjson(p, pop)
    build_snapshot(lake, reg.get(CENSUS), [raw_fetch(CENSUS_URL, pop)], [p])
    return reg, Engine(registry=reg, lake=lake, hub=None, fetch_at_run_time=False), request.param


def _table(out: Any) -> list[dict[str, Any]]:
    assert isinstance(out, dict) and "rows" in out, out
    return [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]


@pytest.mark.parametrize(("ds_id", "label"), [s[:2] for s in SOURCES], ids=IDS)
def test_each_source_has_a_neuroinvasive_and_an_all_cases_series(ds_id: str, label: str) -> None:
    ds = load_registry(ROOT).get(ds_id)
    assert ds.entry.conditions.labels == [label]
    assert sorted(s.filters["type_of_case"] for s in ds.semantic.series) == [ALL, NEURO]
    assert {s.condition for s in ds.semantic.series} == {label}
    assert ds.contract.total_rows == "year LIKE '%-%'"
    all_cases = next(s for s in ds.semantic.series if s.filters["type_of_case"] == ALL)
    neuro = next(s for s in ds.semantic.series if s.filters["type_of_case"] == NEURO)
    assert all_cases.not_for_comparison is not None
    assert all_cases.not_for_comparison.beside == neuro.label
    assert neuro.not_for_comparison is None


def test_neuroinvasive_counts_read_by_year_without_the_cumulative_row(
    real: tuple[Registry, Engine, tuple[str, ...]],
) -> None:
    reg, eng, (ds_id, _label, state, _postal, _fips) = real
    ds = reg.get(ds_id)
    s = next(x for x in ds.semantic.series if x.filters == {"type_of_case": NEURO})
    got, unmatched = analysis.read_series(eng, ds, s, [state], None, None)
    assert unmatched == []
    assert sorted((o.year, o.value) for o in got) == [(int(y), float(n)) for y, (_a, n) in YEARS.items()]


def test_a_rate_a_trend_and_a_comparison_answer_for_a_state(
    real: tuple[Registry, Engine, tuple[str, ...]],
) -> None:
    reg, eng, (ds_id, label, state, _postal, _fips) = real
    rate = _table(analysis.get_rate(reg, eng, condition=label, year=2025, locations=[state], source_id=ds_id,
                                    fmt="json"))  # fmt: skip
    assert rate and rate[0]["population"] == 1000000, rate
    trend = analysis.get_trend(reg, eng, condition=label, location=state, fit_on="counts", source_id=ds_id,
                               fmt="json")  # fmt: skip
    assert isinstance(trend, dict) and "refused" not in trend, trend
    both = analysis.compare_rates(reg, eng, condition=f"Neuroinvasive {label}", location=state, year=2025,
                                  other_year=2024, source_id=ds_id, fmt="json")  # fmt: skip
    assert isinstance(both, dict) and "rows" in both and "refused" not in both, both


def _neuro_wordings(label: str) -> list[str]:
    """'Neuroinvasive <label>' and '<virus> neuroinvasive disease', the two wordings the series label carries."""
    virus = label.removesuffix(" disease")
    return [f"Neuroinvasive {label}", f"{virus} neuroinvasive disease"]


@pytest.mark.parametrize(("ds_id", "label"), [s[:2] for s in SOURCES], ids=IDS)
def test_a_neuroinvasive_wording_reads_only_the_neuroinvasive_series(ds_id: str, label: str) -> None:
    """Each wording of neuroinvasive disease names that series alone, never the all-cases series beside it, as for
    cdc_arbonet_wnv (an alias to the dataset's one label would return both)."""
    reg = load_registry(ROOT)
    for asked in _neuro_wordings(label):
        for source_id in (ds_id, None):
            found = [s for d, s in tools.series_for(reg, asked, None, source_id) if d.id == ds_id]
            assert [s.filters for s in found] == [{"type_of_case": NEURO}], (asked, source_id)


@pytest.mark.parametrize(("ds_id", "label"), [s[:2] for s in SOURCES], ids=IDS)
def test_a_question_naming_the_disease_finds_this_source(ds_id: str, label: str) -> None:
    rows = tools.suggest_datasets(load_registry(ROOT), f"{label} cases by state each year", fmt="json")
    assert isinstance(rows, dict)
    assert ds_id in [r[0] for r in rows["rows"][:3]], rows["rows"][:3]


_COLS = {"type": "VARCHAR", "year": "VARCHAR", "state": "VARCHAR", "reported_cases": "BIGINT",
         "legend_categories": "VARCHAR"}  # fmt: skip


def _status(ds_id: str, rows: list[tuple[str, str, str, int]] | list[tuple[str, str, str, int, str | None]],
            rule_id: str) -> str:  # fmt: skip
    """The rule's status on these rows; a row without a fifth value has a blank map band."""
    rules = [r for r in quality.rules_for(load_registry(ROOT).get(ds_id).contract) if r.id == rule_id]
    assert len(rules) == 1, rule_id
    con = duckdb.connect()
    con.execute(f"CREATE TABLE t ({', '.join(f'{c} {t}' for c, t in _COLS.items())})")
    for r in rows:
        con.execute("INSERT INTO t VALUES (?, ?, ?, ?, ?)", [*r, None][:5])
    return str(quality.run_rules(con, "t", rules).results[0]["status"])


@pytest.mark.parametrize("ds_id", IDS)
def test_each_rule_fires_on_the_case_it_names(ds_id: str) -> None:
    neuro = "neuroinvasive_not_above_all_cases"
    assert _status(ds_id, [(ALL, "2025", "MI", 5), (NEURO, "2025", "MI", 5)], neuro) == "pass"
    assert _status(ds_id, [(ALL, "2025", "MI", 4), (NEURO, "2025", "MI", 5)], neuro) == "fail"
    assert _status(ds_id, [(NEURO, "2025", "MI", 5)], neuro) == "pass"  # the warning below watches a lone row
    alone = "neuroinvasive_row_has_an_all_cases_row"
    assert _status(ds_id, [(ALL, "2025", "MI", 5), (NEURO, "2025", "MI", 5)], alone) == "pass"
    assert _status(ds_id, [(NEURO, "2025", "MI", 5)], alone) == "warn"
    kind = "type_is_a_published_type"
    assert _status(ds_id, [(ALL, "2025", "MI", 5), (NEURO, "2025", "MI", 5)], kind) == "pass"
    assert _status(ds_id, [("Neuroinvasive cases", "2025", "MI", 5)], kind) == "fail"
    cum = "cumulative_rows_equal_their_years"
    good = [(ALL, "2024", "MI", 2), (ALL, "2025", "MI", 3), (ALL, "2024-2025", "MI", 5)]
    assert _status(ds_id, good, cum) == "pass"
    assert _status(ds_id, [*good[:2], (ALL, "2024-2025", "MI", 6)], cum) == "warn"
    year = "year_is_a_year_or_the_period"
    assert _status(ds_id, [(ALL, "2025", "MI", 1), (ALL, "2003-2025", "MI", 1)], year) == "pass"
    assert _status(ds_id, [(ALL, "2025*", "MI", 1)], year) == "fail"
    key = "one_row_per_type_year_state"
    assert _status(ds_id, [(ALL, "2025", "MI", 1)], key) == "pass"
    assert _status(ds_id, [(ALL, "2025", "MI", 1)] * 2, key) == "warn"
    band = "legend_band_is_a_map_band"
    on_map = [(ALL, "2025", "MI", 1, "1 to 3"), (ALL, "2024", "MI", 12, ">10"), (ALL, "2023", "MI", 1, None)]
    assert _status(ds_id, on_map, band) == "pass"
    assert _status(ds_id, [(ALL, "2025", "MI", 1, "1 to 6")], band) == "warn"
