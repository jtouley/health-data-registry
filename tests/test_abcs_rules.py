"""The contract rules every CDC ABCs source shares, checked once for each of the five (#1001).

Each source's own bad records, which trip the rules that exist to catch them, stay in its own test file."""

from __future__ import annotations

import importlib
from types import ModuleType

import pytest

from tests.abcs import statuses

ABCS = (
    "cdc_abcs_group_a_strep",
    "cdc_abcs_group_b_strep",
    "cdc_abcs_haemophilus_influenzae",
    "cdc_abcs_meningococcal",
    "cdc_abcs_pneumococcal",
)


def _source(name: str) -> ModuleType:
    module = importlib.import_module(f"tests.test_source_{name}")
    assert name == module.DS
    return module


@pytest.mark.parametrize("name", ABCS)
def test_every_contract_rule_passes_on_publisher_shaped_records(name: str) -> None:
    source = _source(name)
    assert set(statuses(source.DS, source.RECORDS).values()) == {"pass"}


@pytest.mark.parametrize("name", ABCS)
def test_an_all_empty_unit_fails_its_fill_rate_rule(name: str) -> None:
    """A range check passes on a unit with no values, so each unit's fill-rate rule must fail instead."""
    source = _source(name)
    blanked = [
        {k: v for k, v in r.items() if not (k == "value" and r["units"] == source.PCT)}
        for r in source.RECORDS
    ]
    got = statuses(source.DS, blanked)
    assert got["percents_between_0_and_100"] == "pass"
    assert got["percent_values_present"] == "fail"


@pytest.mark.parametrize("name", ABCS)
def test_a_race_label_cdc_has_never_used_fails_the_race_label_rule(name: str) -> None:
    """#892: a race question is matched against CDC's four Race-view labels, so a new one is caught, not missed."""
    source = _source(name)
    relabelled = [
        {**r, "viewby2": "Asian"} if r.get("viewby") == "Race" and r.get("viewby2") == "Black" else r
        for r in source.RECORDS
    ]
    got = statuses(source.DS, relabelled)
    assert got["race_view_labels_are_known"] == "fail"
    assert statuses(source.DS, source.RECORDS)["race_view_labels_are_known"] == "pass"


@pytest.mark.parametrize("name", ABCS)
def test_no_race_rows_fails_the_race_fill_rate_rule(name: str) -> None:
    """The label rule passes on a table with no Race rows, so the Race view's fill-rate rule warns instead."""
    source = _source(name)
    got = statuses(source.DS, [r for r in source.RECORDS if r.get("viewby") != "Race"])
    assert got["race_view_labels_are_known"] == "pass"
    assert got["race_view_values_present"] == "warn"


def test_every_abcs_source_is_listed() -> None:
    from health_data_registry.registry import load_registry
    from tests.abcs import ROOT

    # The summary tables these rules are about; the serotype case counts are another shape, tested in their own file.
    catalogued = {
        ds.id
        for ds in load_registry(ROOT)
        if ds.id.startswith("cdc_abcs_") and ds.entry.shape == "rate_table"
    }
    assert set(ABCS) == catalogued and len(ABCS) == len(set(ABCS))
