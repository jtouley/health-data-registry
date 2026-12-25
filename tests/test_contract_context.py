"""The contracts' `context` (ODCS v3.2.0; ADR 0007): guidance for readers and AI tools, never a new fact."""

from __future__ import annotations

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


def _ed(week: str, place: str, source: str, county: str, fips: str, **percents: str) -> dict[str, Any]:
    """One made-up NSSP emergency department row; a county row carries its Health Service Area."""
    row: dict[str, Any] = dict.fromkeys(fixture_records("cdc_nssp_ed_trajectories")[0])
    return row | {"week_end": week, "geography": place, "trend_source": source, "county": county, "fips": fips,
                  "hsa": county, "hsa_counties": county, "hsa_nci_id": fips, "buildnumber": week} | percents  # fmt: skip


def _resp(week: str, rate: str, season: str = "2025-26", state: str = "Michigan") -> dict[str, Any]:
    """One made-up RESP-NET cumulative-rate row for all patients of one site."""
    return {"surveillance_network": "FluSurv-NET", "season": season, "date_type": "Week Ending Date",
            "date": f"{week}T00:00:00.000", "age_category": "Overall", "race": "All", "sex": "All", "state": state,
            "data_type": "Cumulative Rate", "estimate_type": "Rate per 100,000", "rate_type": "Observed",
            "estimate": rate}  # fmt: skip


CAURIS, LEGIONELLOSIS = "Candida auris, clinical", "Legionellosis"


# Made-up rows for each source with stored queries, and what each query says of them, in the contract's order. CDC
# renamed its areas in 2025, so each place is there under both spellings.
STORED_QUERIES: dict[str, tuple[list[dict[str, Any]], list[list[list[Any]]]]] = {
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
    "cdc_nssp_ed_trajectories": (
        [
            _ed("2024-11-02", "Michigan", "State", "All", "26000", percent_visits_influenza="1.5"),
            _ed("2024-11-09", "Michigan", "State", "All", "26000", percent_visits_influenza="2.5"),
            # Ohio's counties have no COVID-19 percent in the latest week; an older week's doesn't count.
            _ed("2024-11-02", "Ohio", "HSA", "Toy", "39001", percent_visits_covid="1.0"),
            _ed("2024-11-09", "Ohio", "HSA", "Toy", "39001"),
            _ed("2024-11-09", "Michigan", "HSA", "Toy", "26001", percent_visits_covid="0.0"),
        ],
        [
            [["2024-11-09", 2.5], ["2024-11-02", 1.5]],
            [["Ohio"]],
        ],
    ),
    "cdc_respnet": (
        [
            _resp("2026-09-26", "40.0"),
            _resp("2026-10-03", "41.0"),
            _resp("2026-10-10", "1.0", "2026-27"),
            _resp("2026-10-03", "90.0", state="Ohio"),
        ],
        [[["2026-10-03", 41.0]]],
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
