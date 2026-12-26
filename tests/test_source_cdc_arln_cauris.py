"""cdc_arln_cauris (ARPSP C. Auris, data.cdc.gov mdwz-ar4b) through the real catalog.

Synthetic records only (hard rule 5): the values below are made up; the field names and labels are the publisher's.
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

ROOT = Path(__file__).resolve().parents[1]
DS = "cdc_arln_cauris"
IDS = {"Fluconazole": ("Azole", "1", "3"), "Micafungin Or Anidulafungin": ("Echinocandin", "2", "1")}


def _row(drug: str, year: str, state: str | None, n: str, r: str, share: str, geo: str) -> dict[str, str]:
    cls, classid, drugid = IDS[drug]
    out = {"antifungal_class": cls, "drug": drug, "year": year, "number_of_isolates": n,
           "number_of_resistant_isolates": r, "percent_resistant": share, "classid": classid, "drugid": drugid,
           "eventyearid": str(int(year) - 1715), "geographyid": geo}  # fmt: skip
    if state:
        out["state_abbreviation"] = state
        out["region"] = "National" if state == "US" else "Midwest"
    return out


RECORDS = [
    # 2024: the United States row is Michigan + Ohio + the row with no state (160 + 40 + 24 = 224).
    _row("Fluconazole", "2024", "US", "224", "210", "0.9375", "69"),
    _row("Fluconazole", "2024", "MI", "160", "156", "0.975", "62"),
    _row("Fluconazole", "2024", "OH", "40", "34", "0.85", "79"),
    _row("Fluconazole", "2024", None, "24", "20", "0.8333333", "354"),
    # The same Michigan isolates tested against the echinocandins: never added to the fluconazole rows.
    _row("Micafungin Or Anidulafungin", "2024", "MI", "160", "11", "0.06875", "62"),
    _row("Fluconazole", "2023", "MI", "140", "140", "1.0", "62"),
]


@pytest.fixture
def real(tmp_path: Path) -> tuple[Registry, Engine]:
    reg = load_registry(ROOT)
    lake = tmp_path / "lake"
    lake.mkdir()
    f = tmp_path / "p.ndjson"
    write_ndjson(f, RECORDS)
    build_snapshot(
        lake, reg.get(DS), [raw_fetch("https://data.cdc.gov/resource/mdwz-ar4b.json", RECORDS)], [f]
    )
    return reg, Engine(registry=reg, lake=lake)


def _table(out: Any) -> list[dict[str, Any]]:
    assert isinstance(out, dict) and "rows" in out, out
    return [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]


def test_a_plain_c_auris_question_never_gets_a_resistance_share() -> None:
    """Isolates tested aren't cases: a C. auris question that doesn't ask about resistance gets no series here,
    unless it is pinned to this source (the maintainer's decision of 9 Dec 2026), when the answer says what the
    share is and is not, from the contract's measureMeaning."""
    reg = load_registry(ROOT)
    for words in ("C. auris", "Candida auris"):
        assert not [ds for ds, _ in tools.series_for(reg, words) if ds.id == DS]
        pinned = tools.series_for(reg, words, None, DS)
        assert pinned and all(ds.id == DS for ds, _ in pinned)
        notes = tools.meaning_notes(reg, words, pinned)
        assert any("not a percent" in n for n in notes), notes


def test_a_resistance_question_reads_each_drug_as_its_own_series() -> None:
    found = tools.series_for(load_registry(ROOT), "C. auris antifungal resistance", None, DS)
    drugs = [s.filters["drug"] for _, s in found]
    assert len(drugs) == len(set(drugs)) == 6
    assert all(s.measure == "estimate" for _, s in found)  # a proportion, never labelled a percent


@pytest.mark.parametrize(
    "words",
    ["Candida auris antifungal resistance", "Candidozyma auris resistance", "C. auris resistance",
     "antifungal resistance in Candida auris"],
)  # fmt: skip
def test_the_full_name_and_the_declared_alias_find_the_resistance_series(words: str) -> None:
    """Unpinned: the organism's full name and its declared alias (Candidozyma auris) find the six series too."""
    found = [s for ds, s in tools.series_for(load_registry(ROOT), words) if ds.id == DS]
    assert len(found) == 6, words


def test_the_series_carry_the_catalog_condition_so_gbd_alignment_finds_its_key() -> None:
    """get_aligned_with_gbd matches a series to the catalog's gbd.causes by condition."""
    ds = load_registry(ROOT).get(DS)
    gbd = {g.condition for g in ds.entry.gbd.causes}
    assert ds.semantic.series and all(s.condition in gbd for s in ds.semantic.series)


def test_the_place_basis_is_unresolved_so_rows_are_not_keyed_to_gbd_locations() -> None:
    assert load_registry(ROOT).get(DS).contract.geography_basis_unresolved


def test_the_share_is_read_as_published_by_state_and_year(real: tuple[Registry, Engine]) -> None:
    reg, eng = real
    out = tools.get_series(reg, eng, condition="C. auris antifungal resistance", locations=["Michigan"],
                           source_id=DS, fmt="json")  # fmt: skip
    rows = {(r["condition"], str(r["year"])): r["value"] for r in _table(out)}
    fluconazole = {k: v for k, v in rows.items() if "fluconazole" in k[0]}
    assert sorted(fluconazole.values()) == [0.975, 1.0]  # proportions as CDC sent them, never rescaled
    echino = [v for k, v in rows.items() if "echinocandin" in k[0]]
    assert echino == [0.06875]  # its own series, never added to fluconazole


def test_no_rate_per_100000_is_built_from_isolates(real: tuple[Registry, Engine]) -> None:
    """get_rate gives CDC's own share as published, with no Census population applied: isolates aren't people."""
    reg, eng = real
    out = analysis.get_rate(reg, eng, condition="C. auris antifungal resistance", year=2024,
                            locations=["Michigan"], source_id=DS, fmt="json")  # fmt: skip
    rows = _table(out)
    assert {r["value"] for r in rows} == {0.975, 0.06875}
    assert all(r["computed"].startswith("as published") for r in rows)
    # How the words were read comes first (a declared synonym), then one note a row.
    read_as, *rest = out["notes"]
    assert read_as.startswith(f"{DS}: 'C. auris antifungal resistance' is read as")
    assert all("no Census population is applied" in n for n in rest[: len(rows)])


_COLS = {
    "drug": "VARCHAR", "year": "BIGINT", "state_abbreviation": "VARCHAR", "number_of_isolates": "BIGINT",
    "number_of_resistant_isolates": "BIGINT", "percent_resistant": "DOUBLE", "drugid": "BIGINT",
    "eventyearid": "BIGINT", "geographyid": "BIGINT",
}  # fmt: skip
_GOOD = {
    "drug": "Fluconazole", "year": 2024, "state_abbreviation": "MI", "number_of_isolates": 160,
    "number_of_resistant_isolates": 156, "percent_resistant": 0.975, "drugid": 3, "eventyearid": 309,
    "geographyid": 62,
}  # fmt: skip


def _status(rows: list[dict[str, Any]], rule_id: str) -> str:
    rules = [r for r in quality.rules_for(load_registry(ROOT).get(DS).contract) if r.id == rule_id]
    assert len(rules) == 1, rule_id
    con = duckdb.connect()
    con.execute(f"CREATE TABLE t ({', '.join(f'{c} {t}' for c, t in _COLS.items())})")
    for r in rows:
        con.execute(f"INSERT INTO t VALUES ({', '.join('?' for _ in _COLS)})", [r[c] for c in _COLS])
    return str(quality.run_rules(con, "t", rules).results[0]["status"])


def test_more_resistant_than_tested_fails() -> None:
    assert _status([_GOOD], "resistant_not_above_tested") == "pass"
    assert _status([{**_GOOD, "number_of_resistant_isolates": 161}], "resistant_not_above_tested") == "fail"


def test_a_share_that_is_not_resistant_over_tested_fails() -> None:
    assert _status([_GOOD], "share_matches_counts") == "pass"
    assert (
        _status([{**_GOOD, "percent_resistant": 97.5}], "share_matches_counts") == "fail"
    )  # a percent, not 0-1


_US = {**_GOOD, "state_abbreviation": "US", "number_of_isolates": 184, "geographyid": 69}
_NO_STATE = {**_GOOD, "state_abbreviation": None, "number_of_isolates": 24, "geographyid": 354}


@pytest.mark.parametrize(
    ("rows", "status"),
    [
        ([_US, _GOOD, _NO_STATE], "pass"),
        ([{**_US, "number_of_isolates": 185}, _GOOD, _NO_STATE], "warn"),
        ([_US, _GOOD], "warn"),  # the row with no state is part of the total
        ([_GOOD, _NO_STATE], "warn"),  # no United States row
        ([_US], "warn"),  # nothing to add up
        # An empty count is never read as 0, even where the other rows already reach the total.
        ([_US, _GOOD, _NO_STATE, {**_GOOD, "number_of_isolates": None}], "warn"),
        ([{**_US, "number_of_isolates": None}, {**_GOOD, "number_of_isolates": None}], "warn"),
    ],
)
def test_the_us_row_is_every_other_row_for_each_drug_and_year(
    rows: list[dict[str, Any]], status: str
) -> None:
    assert _status(rows, "us_tested_equals_the_other_rows") == status
    # Another year that reconciles never hides this one.
    other = [{**r, "year": 2023} for r in (_US, _GOOD, _NO_STATE)]
    assert _status([*rows, *other], "us_tested_equals_the_other_rows") == status


def test_a_repeated_drug_year_and_place_warns() -> None:
    assert _status([_GOOD], "one_row_per_drug_year_place") == "pass"
    assert _status([_GOOD, _GOOD], "one_row_per_drug_year_place") == "warn"


@pytest.mark.parametrize(
    ("words", "drug"),
    [
        ("fluconazole resistance in C. auris", "Fluconazole"),
        ("echinocandin-resistant C. auris", "Micafungin Or Anidulafungin"),
        ("amphotericin B resistant C. auris", "Amphotericin B"),
    ],
)
def test_a_question_naming_a_drug_finds_the_resistance_series(words: str, drug: str) -> None:
    # #503: it was told no source reports it. Each row says its drug, and the drug asked is among them.
    found = tools.series_for(load_registry(ROOT), words)
    assert drug in {s.filters["drug"] for ds, s in found if ds.id == DS}


@pytest.mark.parametrize(
    "question",
    ["liposomal amphotericin B for leishmaniasis", "fluconazole prophylaxis in cryptococcal disease"],
)
def test_a_drug_alone_never_offers_the_resistance_shares(question: str) -> None:
    out = tools.suggest_datasets(load_registry(ROOT), question, fmt="json")
    assert isinstance(out, dict), out
    rows = [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]
    assert [r["can_answer"] for r in rows if r["source_id"] == DS] in ([], ["no"])
