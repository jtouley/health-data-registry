"""The names clinicians use for the ABCs streptococci ("group A strep", "group B strep", "GBS"). Made-up rows."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from health_data_registry import tools
from health_data_registry.query import Engine
from tests import source_cdc_abcs_group_a_strep_helpers as gas
from tests.fixture_lake_helpers import built

GBS = "cdc_abcs_group_b_strep"
ROW = {
    "year": "2024",
    "bacteria": "group B Streptococcus",
    "topic": "Case rates",
    "units": "Per 100,000 population",
}
ONSET = {
    **ROW,
    "viewby": "Infants, early and late-onset",
    "viewby2": "Early-onset",
    "value": "0.15",
}
ALL_AGES = {**ROW, "viewby": "Overall", "value": "8.3"}


def _rates(engine: Engine, condition: str, **more: Any) -> list[tuple[Any, str]]:
    """Each rate row's value and series label, in the order the answer gives them."""
    out = tools.get_series(engine.registry, engine, condition=condition, measure="rate", fmt="json", **more)
    assert isinstance(out, dict) and out.get("rows"), out
    at = {c: i for i, c in enumerate(out["columns"])}
    return [(r[at["value"]], r[at["condition"]]) for r in out["rows"]]


def test_group_a_strep_reaches_the_group_a_source(tmp_path: Path) -> None:
    engine, _ = built(tmp_path, gas.DS, gas.RECORDS)
    got = _rates(engine, "group A strep")
    assert sorted(value for value, _ in got) == [6.5, 7.5], got  # both of CDC's spellings' all-ages rows


@pytest.mark.parametrize("asked", ["group B strep", "GBS"])
def test_a_group_b_strep_name_gets_the_all_ages_rate_and_no_onset_row(tmp_path: Path, asked: str) -> None:
    """The onset rows are per 1,000 live births: a plain question by either name must not get them."""
    engine, _ = built(tmp_path, GBS, [ALL_AGES, ONSET])
    for more in ({}, {"source_id": GBS}):
        assert [value for value, _ in _rates(engine, asked, **more)] == [8.3]


def test_the_abbreviation_says_it_is_not_guillain_barre(tmp_path: Path) -> None:
    engine, _ = built(tmp_path, GBS, [ALL_AGES])
    out = tools.get_series(engine.registry, engine, condition="GBS", fmt="json")
    assert isinstance(out, dict)
    assert any("not as Guillain-Barré syndrome" in n for n in out["notes"]), out["notes"]
    other = tools.get_series(engine.registry, engine, condition="Guillain-Barré syndrome", fmt="json")
    assert isinstance(other, dict) and not other.get("rows"), other


@pytest.mark.parametrize("asked", ["group A strep", "group A Streptococcus"])
def test_group_a_never_gets_group_b(tmp_path: Path, asked: str) -> None:
    """Group A and group B are different organisms: the live server gave group B's rate for "group A Streptococcus"
    on 25 Dec 2026, because the "a" was read as filler."""
    engine, _ = built(tmp_path, GBS, [ALL_AGES])
    out = tools.get_series(engine.registry, engine, condition=asked, fmt="json")
    assert isinstance(out, dict) and not out.get("rows"), out
