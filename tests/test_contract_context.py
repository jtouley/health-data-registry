"""The contracts' `context` (ODCS v3.2.0; ADR 0007): guidance for readers and AI tools, never a new fact."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import pytest

from health_data_registry.editions import definitions
from health_data_registry.registry import Dataset, load_registry
from tests.fixture_lake_helpers import built, fixture_records

REPO = Path(__file__).resolve().parents[1]
REGISTRY = load_registry(REPO)


def _contexts(ds: Dataset) -> list[dict[str, Any]]:
    raw = ds.contract.raw
    return [c for c in (raw.get("context"), raw["schema"][0].get("context")) if c]


def _without_context(node: Any) -> Any:
    if isinstance(node, dict):
        return {k: _without_context(v) for k, v in node.items() if k != "context"}
    return [_without_context(v) for v in node] if isinstance(node, list) else node


WITH_CONTEXT = [ds.id for ds in REGISTRY if _contexts(ds)]
ANSWERS = {
    ds.id: queries
    for ds in REGISTRY
    if (
        queries := [
            s["answer"] for c in _contexts(ds) for s in c.get("verifiedStatements") or [] if "answer" in s
        ]
    )
}


@pytest.mark.parametrize("dataset_id", WITH_CONTEXT)
def test_context_cites_only_what_the_contract_already_cites(dataset_id: str) -> None:
    ds = REGISTRY.get(dataset_id)
    cited = set(definitions(_without_context(ds.contract.raw)))
    constraints = [c for level in _contexts(ds) for c in level.get("constraints") or []]
    assert set(definitions(constraints)) <= cited
    assert all(c["constraint"].startswith("Do not ") for c in constraints)
    ids = [c["id"] for c in constraints]
    assert len(set(ids)) == len(ids)


def _nndss(
    states: str, year: int, week: int, label: str, m3: str | None, flag: str | None = None
) -> dict[str, Any]:
    """One made-up NNDSS row: a summary area carries location2, a single jurisdiction location1."""
    row: dict[str, Any] = dict.fromkeys(fixture_records("cdc_nndss_weekly")[0])
    home = "location2" if "RESIDENTS" in states.upper() else "location1"
    return row | {
        "states": states, "year": str(year), "week": str(week), "label": label, "m3": m3, "m3_flag": flag, home: states,
        "m1_flag": "-", "m2_flag": "-", "m4_flag": "-",
    }  # fmt: skip


def _covid(level: str, week: str, posted: str, percent: str) -> dict[str, str]:
    """One made-up release row of CDC's COVID-19 positivity by HHS region."""
    return {
        "level": level,
        "mmwrweek_end": f"{week}T00:00:00.000",
        "posted": f"{posted}T10:00:00.000",
        "percent_pos": percent,
        "number_tested": "100",
    }


CAURIS, LEGIONELLOSIS = "Candida auris, clinical", "Legionellosis"


def _coverage(vaccine: str, period: str, place: str, estimate: str) -> dict[str, Any]:
    """One made-up nursing home coverage row for all residents."""
    return {
        "vaccine": vaccine, "geography_type": "HHS Regions/National" if place == "United States" else "States",
        "geography": place, "year_season": period, "dimension_type": "All Residents", "dimension": ">=18 Years",
        "coverage_estimate": estimate, "population_sample_size": "100",
    }  # fmt: skip


def _personnel(season: str, place: str, group: str, estimate: str) -> dict[str, Any]:
    """One made-up health care personnel coverage row."""
    return {
        "vaccine": "Seasonal Influenza", "geography_type": "National" if place == "United States" else "States",
        "geography": place, "year_season": season, "dimension": group, "coverage_estimate": estimate,
        "population_sample_size": "100",
    }  # fmt: skip


def _burden(kind: str, week: str, low: str, high: str) -> dict[str, Any]:
    """One made-up row of CDC's burden tables, in the publisher's field names."""
    return {"burden": kind, "season": "2024-2025", "date": f"{week}T00:00:00.000", "low": low, "high": high}


# Made-up rows for each source with stored queries, and what each query says of them, in the contract's order. CDC
# renamed its areas in 2025, so each place is there under both spellings.
STORED_QUERIES: dict[str, tuple[list[dict[str, Any]], list[list[list[Any]]]]] = {
    "cdc_preliminary_covid_burden_estimates": (
        [
            _burden(kind, week, low, high)
            for week, kind, low, high in [
                ("2025-07-05", "Deaths", "10", "15"),
                ("2025-07-05", "Hospitalizations", "20", "25"),
                ("2025-07-05", "Illnesses", "30", "35"),
                ("2025-07-05", "Outpatient visits", "40", "45"),
                ("2025-07-12", "Deaths", "1", "2"),
            ]
        ],
        [
            [
                ["Deaths", 10.0, 15.0],
                ["Hospitalizations", 20.0, 25.0],
                ["Illnesses", 30.0, 35.0],
                ["Outpatient visits", 40.0, 45.0],
            ]
        ],
    ),
    "cdc_preliminary_rsv_burden_estimates": (
        [
            _burden(kind, week, low, high)
            for week, kind, low, high in [
                ("2025-05-03", "Deaths", "10", "15"),
                ("2025-05-03", "Hospitalizations", "20", "25"),
                ("2025-05-03", "Outpatient visits", "30", "35"),
                ("2025-05-10", "Deaths", "1", "2"),
            ]
        ],
        [[["Deaths", 10.0, 15.0], ["Hospitalizations", 20.0, 25.0], ["Outpatient visits", 30.0, 35.0]]],
    ),
    "cdc_nndss_weekly": (
        [
            _nndss("MICHIGAN", 2024, 51, CAURIS, "8"),
            _nndss("MICHIGAN", 2024, 52, CAURIS, "9"),
            _nndss("Michigan", 2025, 1, CAURIS, "2"),
            _nndss("Michigan", 2025, 2, CAURIS, None, "-"),
            _nndss("OHIO", 2024, 52, CAURIS, "12"),
            _nndss("KANSAS", 2024, 29, CAURIS, "1"),
            _nndss("KANSAS", 2024, 52, CAURIS, None, "-"),
            _nndss("FLORIDA", 2024, 52, CAURIS, None, "N"),
            _nndss("US RESIDENTS", 2024, 52, CAURIS, "21"),
            _nndss("US RESIDENTS", 2024, 52, LEGIONELLOSIS, "70"),
            _nndss("U.S. Residents", 2025, 1, LEGIONELLOSIS, "3"),
            _nndss("MICHIGAN", 2024, 52, LEGIONELLOSIS, "5"),
        ],
        [
            [[2024, 52, 9], [2025, 1, 2]],
            [[2024, 52, 70], [2025, 1, 3]],
            [
                ["OHIO", 52, 12, None],
                ["MICHIGAN", 52, 9, None],
                ["KANSAS", 29, 1, None],
                ["FLORIDA", None, None, "N"],
            ],
        ],
    ),
    "cdc_nursing_home_vax_coverage": (
        [
            _coverage("Seasonal Influenza", "2014-15", "Michigan", "74.4"),
            _coverage("Seasonal Influenza", "2014-15", "United States", "75.7"),
            _coverage("Pneumococcal", "2014", "Michigan", "79.3"),
            _coverage("Pneumococcal", "2014", "United States", "78.4"),
            _coverage("Seasonal Influenza", "2013-14", "Michigan", "75.9"),
        ],
        [[["Michigan", 74.4], ["United States", 75.7]], [["Michigan", 79.3], ["United States", 78.4]]],
    ),
    "cdc_hcp_flu_vax_coverage": (
        [
            _personnel("2018-19", "Michigan", "All Health Care Personnel", "92.2"),
            _personnel("2018-19", "United States", "All Health Care Personnel", "90.0"),
            _personnel("2018-19", "Michigan", "Employees", "93.5"),
            _personnel("2017-18", "Michigan", "All Health Care Personnel", "90.6"),
        ],
        [[["Michigan", 92.2], ["United States", 90.0]]],
    ),
    "cdc_nrevss_covid_regions": (
        [
            _covid("National", "2024-08-03", "2024-08-09", "9.0"),
            _covid("National", "2024-08-10", "2024-08-16", "20.0"),
            _covid("National", "2024-08-10", "2024-08-23", "11.0"),
            _covid("Region 5", "2024-08-10", "2024-08-23", "30.0"),
            _covid("National", "2025-08-23", "2025-08-29", "7.0"),
            _covid("National", "2025-08-30", "2025-09-05", "6.0"),
        ],
        # The later release's 11.0 is read, not the earlier 20.0, and no region's row.
        [[[date(2024, 8, 10), 11.0]], [[date(2025, 8, 23), 7.0]]],
    ),
}


@pytest.mark.parametrize("dataset_id", sorted(ANSWERS))
def test_each_stored_query_gives_the_figures_it_should(dataset_id: str, tmp_path: Path) -> None:
    """A stored answer is a query a tool may run as it stands, so it has to pass the server's own guard and read the
    right rows: a misspelt label or place would answer nothing."""
    records, expected = STORED_QUERIES[dataset_id]
    engine, _manifest = built(tmp_path, dataset_id, records)
    got = []
    for sql in ANSWERS[dataset_id]:
        out = engine.query_sql(sql)
        # The server adds a column saying how many counts had no number; the query's own columns are compared.
        own = [n for n, name in enumerate(out["columns"]) if not name.endswith("_values_with_no_number")]
        got.append([[row[n] for n in own] for row in out["rows"]])
    assert got == expected
