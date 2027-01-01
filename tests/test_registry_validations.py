"""Generic catalog, contract and semantic-model validation rules, exercised on minimal toy registries."""

from __future__ import annotations

import copy
import dataclasses
import datetime as dt
from pathlib import Path
from typing import Any

import pytest
import yaml

from health_data_registry.cli import _drift
from health_data_registry.history import METADATA
from health_data_registry.registry import (
    CatalogEntry,
    Discontinued,
    History,
    Registry,
    RegistryError,
    SemanticModel,
    _check_row_flag,
    _cross_check,
    load_registry,
    parse_contract,
)
from tests.conftest import write_registry


def _prop(doc: dict[str, Any], col_name: str) -> dict[str, Any]:
    props: list[dict[str, Any]] = doc["schema"][0]["properties"]
    for item in props:
        if item["name"] == col_name:
            return item
    raise KeyError(col_name)


@pytest.mark.parametrize(
    "bands",
    [
        [],
        [{"label": "0-4", "low": 0, "high": 4}, {"label": "4-9", "low": 4, "high": 9}],
        [{"label": "0-4", "low": 0, "high": 4}, {"label": "6-9", "low": 6, "high": 9}],
        [{"label": "bad", "low": 5, "high": 2}],
        "0-4",
    ],
)
def test_value_bands_refuse_overlapping_gapped_or_malformed_groups(registry: Registry, bands: object) -> None:
    doc = copy.deepcopy(registry.get("toy_cases").contract.raw)
    _prop(doc, "year").setdefault("customProperties", []).append({"property": "valueBands", "value": bands})
    with pytest.raises(RegistryError, match="valueBands"):
        parse_contract(doc, expected_id="toy_cases")


def test_value_bands_belong_on_a_whole_number_dimension(registry: Registry) -> None:
    doc = copy.deepcopy(registry.get("toy_cases").contract.raw)
    _prop(doc, "reporting_area").setdefault("customProperties", []).append(
        {"property": "valueBands", "value": [{"label": "a", "low": 0}]}
    )
    with pytest.raises(RegistryError, match="whole-number dimension"):
        parse_contract(doc, expected_id="toy_cases")


@pytest.mark.parametrize("bad", ["no_such_metric", "case_count"])
def test_limit_of_must_name_another_metric(registry: Registry, bad: str) -> None:
    raw = registry.get("toy_cases").semantic.model_dump(mode="json")
    raw["series"][0]["limit_of"] = bad
    with pytest.raises(ValueError, match="limit_of"):
        SemanticModel.model_validate(raw)


@pytest.mark.parametrize(
    ("field", "value"),
    [("url", "https://data.cdc.gov/x"), ("url", "http://healthdata.gov/x"), ("why", " ")],
)
def test_copy_of_refuses_invalid_url_or_blank_reason(registry: Registry, field: str, value: str) -> None:
    raw = registry.get("toy_cases").entry.model_dump(mode="json", exclude_none=True)
    raw["copy_of"] = {"publisher": "Example", "url": "https://healthdata.gov/x", "why": "archived copy"}
    raw["copy_of"][field] = value
    with pytest.raises(ValueError, match="copy_of"):
        CatalogEntry.model_validate(raw)


@pytest.mark.parametrize("source", ["http://data.cdc.gov/d/toy0", "https://", "https:///d/toy0"])
def test_discontinued_statement_requires_https_url(source: str) -> None:
    with pytest.raises(ValueError, match="https"):
        Discontinued(date=dt.date(2023, 9, 27), statement="no longer updated", source=source)


def test_discontinued_page_must_be_on_the_sources_own_host(registry: Registry) -> None:
    raw = registry.get("toy_cases").entry.model_dump(mode="json", exclude_none=True)
    raw["discontinued"] = {
        "date": "2023-09-27",
        "statement": "no longer updated",
        "source": "https://example.org/d/toy0",
    }
    with pytest.raises(ValueError, match="not the source's own host"):
        CatalogEntry.model_validate(raw)


def _with_end_date(doc: dict[str, Any]) -> dict[str, Any]:
    doc["schema"][0]["properties"].append(
        {
            "name": "end_date",
            "physicalType": "DATE",
            "logicalType": "date",
            "description": "End date of the period.",
            "customProperties": [
                {"property": "role", "value": "dimension"},
                {"property": "sourceField", "value": "end_date"},
            ],
        }
    )
    return doc


def test_period_through_never_sits_beside_period_marks(registry: Registry) -> None:
    doc = _with_end_date(copy.deepcopy(registry.get("toy_cases").contract.raw))
    year = _prop(doc, "year")
    year["physicalType"] = "VARCHAR"
    year["logicalType"] = "string"
    year_props = year.setdefault("customProperties", [])
    year_props.append({"property": "periodThrough", "value": "end_date"})
    year_props.append({"property": "periodMarks", "value": {"*": "provisional"}})
    with pytest.raises(RegistryError, match="without periodMarks"):
        parse_contract(doc, expected_id="toy_cases")


def test_period_through_only_on_a_yearly_time_dimension(registry: Registry) -> None:
    ds = registry.get("toy_cases")
    doc = _with_end_date(copy.deepcopy(ds.contract.raw))
    _prop(doc, "reporting_area").setdefault("customProperties", []).append(
        {"property": "periodThrough", "value": "end_date"}
    )
    with pytest.raises(RegistryError, match="only a yearly time dimension"):
        _cross_check(ds.entry, parse_contract(doc, expected_id="toy_cases"), ds.semantic)


def test_row_flag_requires_a_coded_column_and_measure_without_its_own_flag(registry: Registry) -> None:
    ds = registry.get("toy_cases")
    m = ds.semantic.measure("cases").model_copy(update={"row_flag": "reporting_area"})
    with pytest.raises(RegistryError, match="with flagCodes"):
        _check_row_flag("toy_cases", ds.contract, m)

    doc = copy.deepcopy(ds.contract.raw)
    doc["schema"][0]["properties"].append(
        {
            "name": "suppression",
            "physicalType": "VARCHAR",
            "logicalType": "string",
            "description": "Suppression flag for cases.",
            "customProperties": [
                {"property": "role", "value": "attribute"},
                {"property": "sourceField", "value": "suppression"},
                {"property": "flagCodes", "value": {"*": "suppressed"}},
                {"property": "flagFor", "value": "cases"},
            ],
        }
    )
    contract_with_flag = parse_contract(doc, expected_id="toy_cases")
    m_with_own = ds.semantic.measure("cases").model_copy(update={"row_flag": "suppression"})
    with pytest.raises(RegistryError, match="the flag"):
        _check_row_flag("toy_cases", contract_with_flag, m_with_own)


@pytest.mark.parametrize("second_metrics", [{"case_count": "case_count"}, {}])
def test_overlapping_breakdowns_on_same_column_are_refused(
    registry: Registry, second_metrics: dict[str, str]
) -> None:
    raw = registry.get("toy_cases").semantic.model_dump(mode="json")
    raw["breakdowns"] = [
        {"by": "sex", "dimension": "state", "source": "toy table", "metrics": {"case_count": "case_count"}},
        {"by": "sex", "dimension": "state", "source": "toy table", "metrics": second_metrics},
    ]
    with pytest.raises(ValueError, match="both read state with the same filters"):
        SemanticModel.model_validate(raw)


def test_label_group_must_be_declared_in_question_words(tmp_path: Path) -> None:
    root = write_registry(tmp_path / "reg")
    sem_path = root / "semantic" / "toy_cases.yaml"
    sem = yaml.safe_load(sem_path.read_text(encoding="utf-8"))
    sem["breakdowns"] = [
        {
            "by": "race_ethnicity",
            "dimension": "condition",
            "source": "toy table",
            "metrics": {"case_count": "case_count"},
            "label_groups": {"Legionellosis": "nonexistent question word group"},
        }
    ]
    sem_path.write_text(yaml.safe_dump(sem, sort_keys=False), encoding="utf-8")
    with pytest.raises(RegistryError, match="label group 'nonexistent question word group'"):
        load_registry(root)


def test_drift_ignores_retired_fields_and_metadata_but_flags_missing_active_field(registry: Registry) -> None:
    ds = registry.get("toy_cases")
    with_history = dataclasses.replace(
        ds,
        entry=ds.entry.model_copy(
            update={
                "history": History(
                    read_every_days=7,
                    key=["states", "year"],
                    keep="latest_of_each",
                    retired_fields=["legacy_col"],
                )
            }
        ),
    )
    reads = ["states", "year", "legacy_col", *sorted(METADATA)]
    assert _drift(with_history, reads, {"states", "year"}) == ""
    assert "states" in _drift(with_history, reads, {"year"})
