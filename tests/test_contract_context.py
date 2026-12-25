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


CAURIS, LEGIONELLOSIS = "Candida auris, clinical", "Legionellosis"


def _sti(member: str, year: str, **cells: str) -> dict[str, Any]:
    """One made-up STI Surveillance row, from the spreadsheet whose name starts with `member`."""
    row: dict[str, Any] = dict.fromkeys(("STI", "Sex", "Syphilis Stage", "Cases", "Rate"))
    first = fixture_records("cdc_sti_annual")[0]
    return (
        row
        | {k: first[k] for k in ("document_url", "document_sha256", "document_retrieved_at")}
        | {"data_file": f"Public Spreadsheets/{member} (US 2015-2024).xlsx", "Year": year}
        | cells
    )


CASES_BY_YEAR, GC_RATES = "STI - Cases by Year", "GC - Rates by Sex"
WOMEN, MEN = (f"Syphilis - Cases {who} by Stage and Year" for who in ("Women", "Men"))


def _like_first(dataset_id: str, **cells: str | None) -> dict[str, Any]:
    """The source's first fixture row, with these cells given."""
    return fixture_records(dataset_id)[0] | cells


DX, SR = "cdc_hiv_diagnoses_characteristics", "cdc_hiv_surveillance_report"
SUBTOTAL, FEMALE = "     Subtotal", "Female (≥\u200913 yrs at diagnosis)"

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
    "cdc_sti_annual": (
        [
            _sti(CASES_BY_YEAR, "2019", STI="Chlamydia", Cases="1"),
            _sti(CASES_BY_YEAR, "2024*", STI="Chlamydia", Cases="20"),
            _sti(CASES_BY_YEAR, "2020", STI="Chlamydia", Cases="10"),
            _sti(GC_RATES, "2020", STI="Gonorrhea", Sex="Women", Rate="3.5"),
            _sti(GC_RATES, "2020", STI="Gonorrhea", Sex="Men", Rate="4.5"),
            _sti("CT - Rates by Sex", "2020", STI="Chlamydia", Sex="Men", Rate="9.5"),
            _sti(WOMEN, "2020", Sex="Female", Cases="7", **{"Syphilis Stage": "Primary and secondary"}),
            _sti(MEN, "2020", Sex="Male", Cases="8", **{"Syphilis Stage": "Primary and secondary"}),
        ],
        [
            [["Chlamydia", "2020", 10], ["Chlamydia", "2024*", 20]],
            [["Men", "2020", 4.5], ["Women", "2020", 3.5]],
            [["Primary and secondary", "2020", 7]],
        ],
    ),
    DX: (
        [
            _like_first(DX, characteristic=SUBTOTAL, transmission_group=FEMALE, sheet_row="40"),
            _like_first(
                DX, characteristic=SUBTOTAL, transmission_group=FEMALE.replace("Fem", "M"), sheet_row="33"
            ),
            _like_first(DX, characteristic="Female ", transmission_group=None, sheet_row="6"),
        ],
        [[[2024, 14]]],
    ),
    SR: (
        [
            _like_first(SR, **{"Area of residence": "Michigan", "sheet_row": "27"}),
            _like_first(SR, **{"Area of residence": "Total", "sheet_row": "66"}),
        ],
        [[[2024, 10, 100]]],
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
