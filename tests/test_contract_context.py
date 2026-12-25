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


def _lab(pathogen: str, week: str, place: str, **counts: str) -> dict[str, Any]:
    """One made-up NSSP laboratory row; a suppressed count or percent is left out, as Socrata leaves it."""
    return {"pathogen": pathogen, "mmwr_week_start": week, "mmwr_week_end": week, "geography_type": "state",
            "geography_value": place, **counts}  # fmt: skip


CAURIS, LEGIONELLOSIS = "Candida auris, clinical", "Legionellosis"


def _vax(place: str, year: str, vaccine: str, estimate: str, dose: str = "") -> dict[str, Any]:
    """One made-up SchoolVaxView row."""
    kind = "National" if place in ("United States", "U.S. Median") else "States"
    return {
        "vaccine": vaccine, "dose": dose, "geography_type": kind, "geography": place, "year_season": year,
        "coverage_estimate": estimate, "survey_type": "Census", "foot_notes": "*",
    }  # fmt: skip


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
    "cdc_nssp_lab_positivity": (
        [
            _lab("RSV", "2024-11-02", "MI", test_count="40.0", positive_count="10.0", percent_pos="25.0"),
            _lab("RSV", "2024-11-09", "MI", test_count="0.0", positive_count="0.0"),
            _lab("RSV", "2024-11-09", "OH", test_count="50.0", positive_count="10.0", percent_pos="20.0"),
            _lab("Influenza", "2024-11-02", "MI", test_count="50.0"),
        ],
        [
            [["2024-11-09", 0, 0, None], ["2024-11-02", 40, 10, 25.0]],
            [["Influenza", "MI"]],
        ],
    ),
    "cdc_schoolvaxview_kindergarten": (
        [
            _vax("Michigan", "2023-24", "MMR", "81.0"),
            _vax("Michigan", "2024-25", "MMR", "82.0"),
            _vax("Michigan", "2023-24", "Polio", "83.0"),
            _vax("Ohio", "2023-24", "MMR", "84.0"),
            _vax("Michigan", "2023-24", "Exemption", "1.5", "Any Exemption"),
            _vax("Michigan", "2023-24", "Exemption", "1.2", "Non-Medical Exemption"),
            _vax("U.S. Median", "2023-24", "MMR", "85.0"),
            _vax("United States", "2023-24", "MMR", "86.0"),
            _vax("United States", "2024-25", "MMR", "87.0"),
        ],
        [
            [["Michigan", 81.0, "Census"]],
            [["Michigan", 1.5, "*"]],
            [["United States", 86.0], ["U.S. Median", 85.0]],
        ],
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
