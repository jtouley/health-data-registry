"""#299 PR A: what CDC's clinical C. auris counts hold changed in 2023 (confirmed and probable through 2022, confirmed
only from 2023; CDC WONDER's NNDSS notes). The contract's caseStatusByCondition labels each row by its year, and an
answer spanning the change says so instead of bridging it. Synthetic rows only (hard rule 5)."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml

from health_data_registry import analysis, tools
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, RegistryError, load_registry
from tests.smoke.fixtures import ROOT, nndss
from tests.test_release_blockers import CLIN, LEGIO, _lake, rows

SCREEN = "Candida auris, screening"
BOTH = "confirmed and probable cases"
CONFIRMED = "confirmed cases only"


@pytest.fixture(scope="module")
def served(tmp_path_factory: pytest.TempPathFactory) -> tuple[Registry, Engine]:
    reg = load_registry(ROOT)
    eng = _lake(tmp_path_factory.mktemp("case_status"), reg, [
        nndss("ILLINOIS", CLIN, 2022, 52, m1="3", m3="165", m4="80"),
        nndss("ILLINOIS", CLIN, 2023, 52, m1="4", m3="300", m4="403"),
        nndss("ILLINOIS", CLIN, 2024, 52, m1="5", m3="350", m4="310"),
        nndss("ILLINOIS", SCREEN, 2023, 52, m1="9", m3="900", flag="N"),
        nndss("ILLINOIS", LEGIO, 2022, 52, m1="2", m3="200", m4="190"),
        nndss("ILLINOIS", LEGIO, 2023, 52, m1="2", m3="210", m4="205"),
    ])  # fmt: skip
    return reg, eng


def _series(served: tuple[Registry, Engine], condition: str, start: int, end: int) -> dict[str, Any]:
    reg, eng = served
    out = tools.get_series(reg, eng, condition=condition, locations=["Illinois"], year_start=start, year_end=end,
                           fmt="json")  # fmt: skip
    assert isinstance(out, dict)
    return out


def test_the_contract_declares_the_2023_change_from_cdcs_notes() -> None:
    c = load_registry(ROOT).get("cdc_nndss_weekly").contract
    assert c.case_status_in(CLIN, 2022) == BOTH
    assert c.case_status_in(CLIN, 2023) == CONFIRMED and c.case_status_in(CLIN, 2026) == CONFIRMED
    assert c.case_status_in(SCREEN, 2023) == CONFIRMED and c.case_status_in(SCREEN, 2022) is None
    assert c.case_status_in(LEGIO, 2023) is None


def test_rows_across_2022_and_2023_each_say_what_they_count(served: tuple[Registry, Engine]) -> None:
    out = _series(served, CLIN, 2022, 2023)
    got = {(r["year"], r["observation_type"]): r for r in rows(out)}
    assert got[(2022, "year_end_ytd")]["case_status"] == BOTH
    assert got[(2023, "year_end_ytd")]["case_status"] == CONFIRMED
    assert got[(2023, "subsequent_year_restatement")]["case_status"] == CONFIRMED
    assert "22-ID-05" in got[(2023, "year_end_ytd")]["case_definition"]
    assert (
        got[(2022, "year_end_ytd")]["case_definition"] == ""
    )  # no definition dated before 2023: none claimed
    # The values are as published: the change labels them, it never adjusts or joins them.
    assert got[(2022, "year_end_ytd")]["value"] == 165 and got[(2023, "year_end_ytd")]["value"] == 300
    (note,) = [n for n in out["notes"] if "changed within these years" in n]
    assert "through 2022, confirmed and probable cases" in note and "from 2023, confirmed cases only" in note
    assert "not one series across the change" in note


def test_the_2022_figure_printed_in_the_2023_table_has_no_status_guessed(
    served: tuple[Registry, Engine],
) -> None:
    (row,) = [
        r
        for r in rows(_series(served, CLIN, 2022, 2022))
        if r["observation_type"] == "subsequent_year_restatement"
    ]
    assert row["value"] == 403
    assert row["case_status"].startswith("not stated: printed in")
    assert BOTH in row["case_status"] and CONFIRMED in row["case_status"]
    assert row["case_definition"].startswith("printed under: CSTE position statement 22-ID-05")


def test_one_side_of_the_change_carries_no_change_note(served: tuple[Registry, Engine]) -> None:
    out = _series(served, CLIN, 2023, 2024)
    assert {r["case_status"] for r in rows(out)} == {CONFIRMED}
    assert not [n for n in out["notes"] if "changed within these years" in n]


def test_a_label_with_no_declared_change_keeps_the_series_words(served: tuple[Registry, Engine]) -> None:
    out = _series(served, LEGIO, 2022, 2023)
    assert {r["case_status"] for r in rows(out)} == {
        "as the publisher's label says (NNDSS has no separate case-status column)"
    }
    assert not [n for n in out["notes"] if "changed within these years" in n]


def test_the_gbd_aligned_rows_carry_the_same_status(served: tuple[Registry, Engine]) -> None:
    reg, eng = served
    out = tools.get_aligned_with_gbd(reg, eng, condition=CLIN, locations=["Illinois"], year_start=2022, year_end=2023,
                                     fmt="json")  # fmt: skip
    got = {(r["year"], r["observation_type"]): r["case_status"] for r in rows(out)}
    assert got[(2022, "year_end_ytd")] == BOTH and got[(2023, "year_end_ytd")] == CONFIRMED
    assert any("changed within these years" in n for n in out["notes"])


def test_the_trend_is_split_at_the_dated_definition() -> None:
    ds = load_registry(ROOT).get("cdc_nndss_weekly")
    assert [y for y, _ in analysis.case_definition_years(ds, CLIN)] == [2023]


# ------------------------------------------------------------------------- the registry is strict on the declaration


def _with(tmp_path: Path, value: Any) -> None:
    for d in ("catalog", "contracts", "semantic"):
        shutil.copytree(ROOT / d, tmp_path / d)
    path = tmp_path / "contracts" / "cdc_nndss_weekly.odcs.yaml"
    doc = yaml.safe_load(path.read_text())
    for prop in doc["customProperties"]:
        if prop["property"] == "caseStatusByCondition":
            prop["value"] = value
    path.write_text(yaml.safe_dump(doc, sort_keys=False))


@pytest.mark.parametrize(
    ("value", "match"),
    [
        ({CLIN: "confirmed"}, "is a list"),
        ([{"condition": CLIN, "fromYear": 2023, "caseStatus": "x"}], "exactly the keys"),
        ([{"condition": CLIN, "fromYear": "2023", "toYear": None, "caseStatus": "x"}], "whole number"),
        ([{"condition": CLIN, "fromYear": None, "toYear": None, "caseStatus": "x"}], "give fromYear, toYear"),
        ([{"condition": CLIN, "fromYear": 2024, "toYear": 2023, "caseStatus": "x"}], "is after toYear"),
        ([{"condition": CLIN, "fromYear": 2023, "toYear": None, "caseStatus": " "}], "never empty"),
        (
            [
                {"condition": CLIN, "fromYear": None, "toYear": 2023, "caseStatus": "a"},
                {"condition": CLIN, "fromYear": 2023, "toYear": None, "caseStatus": "b"},
            ],
            "two statuses for some year",
        ),
        (
            [{"condition": "Candida auris", "fromYear": 2023, "toYear": None, "caseStatus": "x"}],
            "no condition label",
        ),
    ],
)
def test_validate_refuses_a_bad_declaration(tmp_path: Path, value: Any, match: str) -> None:
    _with(tmp_path, value)
    with pytest.raises(RegistryError, match=match):
        load_registry(tmp_path)
