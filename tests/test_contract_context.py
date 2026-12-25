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


def _candida(year: int, topic: str, viewby: str, series: str, value: str) -> dict[str, Any]:
    """One made-up candidemia row."""
    return {"yearname": str(year), "topic": topic, "viewby": viewby, "series": series, "value": value}


def _abcs(
    bacteria: str, topic: str, viewby: str, viewby2: str | None, value: str, year: str = "2024"
) -> dict[str, Any]:
    """One made-up ABCs row: the five tables share their columns, and a rate is what the stored queries read."""
    return {
        "year": year, "bacteria": bacteria, "topic": topic, "viewby": viewby, "viewby2": viewby2,
        "units": "Per 100,000 population", "value": value,
    }  # fmt: skip


def _abcs_overall(bacteria: str, topic: str = "Case rates", value: str = "7.0") -> list[dict[str, Any]]:
    """The overall row a stored query asks for, beside an earlier year and an age row it must leave out."""
    return [
        _abcs(bacteria, topic, "Overall", None, value),
        _abcs(bacteria, topic, "Overall", None, "1.0", year="2023"),
        _abcs(bacteria, topic, "Age", "Overall", "99.0"),
    ]


GAS, GBS, HI = "group A Streptococcus", "group B Streptococcus", "Haemophilus influenzae"
MEN, SPN = "Neisseria meningitidis", "Streptococcus pneumoniae"
CAURIS, LEGIONELLOSIS = "Candida auris, clinical", "Legionellosis"
# Made-up rows for each source with stored queries, and what each query says of them, in the contract's order. CDC
# renamed its areas in 2025, so each place is there under both spellings.
STORED_QUERIES: dict[str, tuple[list[dict[str, Any]], list[list[list[Any]]]]] = {
    "cdc_abcs_group_a_strep": (
        [
            *_abcs_overall(GAS),
            _abcs(GAS, "Case rates", "Race", "White", "3.0"),
            _abcs(GAS, "Case rates", "Race", "Black", "2.0"),
        ],
        [[[2024, 7.0]], [["Black", 2.0], ["White", 3.0]]],
    ),
    "cdc_abcs_group_b_strep": (
        [
            *_abcs_overall(GBS),
            _abcs(GBS, "Case rates", "Infants, early and late-onset", "Late-onset", "0.3"),
            _abcs(GBS, "Case rates", "Infants, early and late-onset", "Early-onset", "0.2"),
            _abcs(GBS, "Case rates", "Early-onset, by race", "Black", "0.9"),
        ],
        [[[2024, 7.0]], [["Early-onset", 0.2], ["Late-onset", 0.3]]],
    ),
    "cdc_abcs_haemophilus_influenzae": (
        [
            *_abcs_overall(HI),
            _abcs(HI, "Serotypes", "Overall", "Non-b", "0.5"),
            _abcs(HI, "Serotypes", "Overall", "Hib", "0.1"),
            _abcs(HI, "Serotypes", "a through f", "Hib", "0.1"),
        ],
        [[[2024, 7.0]], [["Hib", 0.1], ["Non-b", 0.5]]],
    ),
    "cdc_abcs_meningococcal": (
        [
            *_abcs_overall(MEN),
            _abcs(MEN, "Serogroups", "Y", None, "0.2"),
            _abcs(MEN, "Serogroups", "B", None, "0.1"),
        ],
        [[[2024, 7.0]], [["B", 0.1], ["Y", 0.2]]],
    ),
    "cdc_abcs_pneumococcal": (
        [*_abcs_overall(SPN, "Case Rates"), *_abcs_overall(SPN, "Death Rates", "1.5")],
        [[[2024, 7.0]], [[2024, 1.5]]],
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
    # Glabrata's share by year from the pooled sites only, then the all-cases incidence: never a site, another
    # species, or the age view's repeat of the total.
    "cdc_haicviz_candidemia": (
        [
            _candida(2018, "Species", "Area: All", "C. glabrata", "0.3"),
            _candida(2017, "Species", "Area: All", "C. glabrata", "0.2"),
            _candida(2017, "Species", "Area: All", "C. albicans", "0.4"),
            _candida(2017, "Species", "Area: Georgia", "C. glabrata", "0.5"),
            _candida(2018, "Incidence", "All cases", "All cases", "7.5"),
            _candida(2017, "Incidence", "All cases", "All cases", "6.5"),
            _candida(2017, "Incidence", "Age", "All cases", "6.5"),
            _candida(2017, "Mortality", "At hospital discharge", "All cases", "1.5"),
        ],
        [
            [[2017, 0.2], [2018, 0.3]],
            [[2017, 6.5], [2018, 7.5]],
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
