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
    """Isolates tested aren't cases: a C. auris question that doesn't ask about resistance gets no series here."""
    reg = load_registry(ROOT)
    assert not tools.series_for(reg, "C. auris", None, DS)
    assert not tools.series_for(reg, "Candida auris", None, DS)


def test_a_resistance_question_reads_each_drug_as_its_own_series() -> None:
    found = tools.series_for(load_registry(ROOT), "C. auris antifungal resistance", None, DS)
    drugs = [s.filters["drug"] for _, s in found]
    assert len(drugs) == len(set(drugs)) == 6
    assert all(s.measure == "estimate" for _, s in found)  # a proportion, never labelled a percent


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
    assert all("no Census population is applied" in n for n in out["notes"][: len(rows)])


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


def test_a_repeated_drug_year_and_place_warns() -> None:
    assert _status([_GOOD], "one_row_per_drug_year_place") == "pass"
    assert _status([_GOOD, _GOOD], "one_row_per_drug_year_place") == "warn"


def test_a_us_row_that_is_not_its_states_plus_the_rows_with_no_state_warns() -> None:
    us = {**_GOOD, "state_abbreviation": "US", "geographyid": 69, "number_of_isolates": 184,
          "number_of_resistant_isolates": 176, "percent_resistant": 176 / 184}  # fmt: skip
    none = {**_GOOD, "state_abbreviation": None, "geographyid": 354, "number_of_isolates": 24,
            "number_of_resistant_isolates": 20, "percent_resistant": 20 / 24}  # fmt: skip
    rule = "us_row_is_states_plus_no_state"
    assert _status([us, _GOOD, none], rule) == "pass"  # 184 = 160 + 24
    assert _status([us, _GOOD], rule) == "warn"  # the row with no state is part of the total
    assert _status([{**us, "number_of_isolates": 185}, _GOOD, none], rule) == "warn"
    assert _status([_GOOD, none], rule) == "pass"  # no United States row: nothing to reconcile


@pytest.mark.parametrize(
    "question",
    [
        "Candida auris antifungal resistance",
        "Candidozyma auris resistance",
        "antifungal resistance in C. auris",
    ],
)
def test_the_organism_is_named_by_its_catalog_label_or_any_declared_alias(question: str) -> None:
    found = tools.series_for(load_registry(ROOT), question, None, DS)
    assert len({s.filters["drug"] for _, s in found}) == 6


@pytest.mark.parametrize(
    ("question", "drugs"),
    [
        ("fluconazole resistance in C. auris", {"Fluconazole"}),
        ("Candida auris amphotericin B resistance", {"Amphotericin B"}),
        ("pan-resistant C. auris", {"Pan Resistant"}),
        (
            "echinocandin resistance in Candida auris",
            {"Micafungin Or Anidulafungin", "Micafungin", "Anidulafungin"},
        ),
    ],
)
def test_a_question_naming_a_drug_or_class_gets_only_that_drug(question: str, drugs: set[str]) -> None:
    found = tools.series_for(load_registry(ROOT), question, None, DS)
    assert {s.filters["drug"] for _, s in found} == drugs


def test_another_organism_with_a_drug_word_gets_nothing_here() -> None:
    assert not tools.series_for(load_registry(ROOT), "fluconazole resistance in Candida glabrata", None, DS)


def test_every_series_is_declared_not_a_human_case_count() -> None:
    ds = load_registry(ROOT).get(DS)
    for s in ds.semantic.series:
        reason = analysis.no_rate_reason(ds, s)
        assert reason is not None and reason[0] == "not_a_human_count", s.label
        assert "isolates" in reason[1]


def test_gbd_alignment_finds_the_proposed_key_but_keys_no_place(real: tuple[Registry, Engine]) -> None:
    """The series share the catalog's gbd.causes condition, but whose state a row is is unresolved, so no row is
    keyed to a GBD location and no IHME call is suggested."""
    reg, eng = real
    out = tools.get_aligned_with_gbd(reg, eng, condition="C. auris antifungal resistance", locations=["Michigan"],
                                     fmt="json")  # fmt: skip
    rows = [r for r in _table(out) if r["source_id"] == DS]
    assert rows and {r["gbd_cause"] for r in rows} == {"Other infectious diseases"}
    assert all(r["gbd_location_name"] == "" and r["suggested_gbd_call"] == "" for r in rows)
    assert any(f"{DS}: no row is keyed to a GBD location" in n for n in out["notes"])
    assert not any("has no GBD cause mapping" in n and DS in n for n in out["notes"])
