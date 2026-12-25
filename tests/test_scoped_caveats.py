"""A data-check warning that names the rows it judges (customProperties.appliesTo, #608) reaches only the answers
that could read those rows. Saying too much is the safe direction: anything unclear keeps the warning.

Synthetic rows only (hard rule 5); the labels are CDC's. The contract is a copy of cdc_respnet's with appliesTo set
here, so these hold whatever the checkout's contract declares.
"""

from __future__ import annotations

import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

from health_data_registry import tools
from health_data_registry.publish import export_public
from health_data_registry.quality import QualityRuleInvalid, parse_rules
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, load_registry
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import raw_fetch
from tests.contract_compatibility_helpers import _registry_copy
from tests.hub_helpers import engine as hub_engine
from tests.registry_cache import REPO

DATASET = "cdc_respnet"
WARNING = "gave a warning: A season's all-ages clinical percent"
FAILURE = "A data check on this source failed: Every percent is under 50"
SLICE = {
    "estimate_type": ["Percent"],
    "data_type": [
        "Admitted to Intensive Care Unit",
        "Invasive Mechanical Ventilation",
        "In-Hospital Death",
        "≥1 Underlying Condition",
    ],
}
WEEKLY = "data_type = 'Weekly Rate'"


def _row(season: str, date: str, data_type: str, value: float) -> dict[str, str]:
    rate = data_type == "Weekly Rate"
    return {
        "surveillance_network": "FluSurv-NET", "season": season, "date_type": "Week Ending Date" if rate else "Season",
        "date": date, "age_category": "Overall", "race": "All", "sex": "All", "state": "Michigan",
        "data_type": data_type, "estimate_type": "Rate per 100,000" if rate else "Percent",
        "rate_type": "Observed" if rate else "", "estimate": str(value),
    }  # fmt: skip


ROWS = [
    _row("2024-25", "2025-01-04T00:00:00.000", "Weekly Rate", 2.5),
    _row("2023-24", "2023-24", "Admitted to Intensive Care Unit", 15.7),
    _row("2024-25", "2024-25", "Admitted to Intensive Care Unit", 16.7),
    _row(
        "2025-26", "2025-26", "Admitted to Intensive Care Unit", 72.8
    ),  # more than twice the others: the warning
]


def _edit(path: Path, change: Callable[[dict[str, Any]], None]) -> None:
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    change(doc)
    path.write_text(yaml.safe_dump(doc, allow_unicode=True, sort_keys=False), encoding="utf-8")


def _registry(
    tmp_path: Path, *, weekly_filter: str = WEEKLY, error_rule: bool = False, live: bool = False
) -> Registry:
    """The copy. With `live`, the same source under terms that forbid redistribution, so it is read from the
    publisher per question; such a source has no dbt-only checks."""
    root = tmp_path / "reg"
    _registry_copy(root, DATASET)
    shutil.copytree(
        REPO / "licenses", root / "licenses"
    )  # export-public publishes the licence's recorded text

    def contract(doc: dict[str, Any]) -> None:
        quality = doc["schema"][0]["quality"]
        (rule,) = [q for q in quality if q["id"] == "overall_clinical_percent_far_from_other_seasons"]
        rule["customProperties"] = [{"property": "appliesTo", "value": SLICE}]
        if live:
            doc["schema"][0]["quality"] = quality = [q for q in quality if q["type"] != "custom"]
        if error_rule:
            quality.append(
                {
                    "id": "percents_under_50",
                    "type": "sql",
                    "dimension": "accuracy",
                    "severity": "error",
                    "query": "SELECT COUNT(*) FROM {object} WHERE estimate_type = 'Percent' AND estimate > 50",
                    "mustBe": 0,
                    "description": "Every percent is under 50 (made up for this test).",
                }  # fmt: skip
            )

    def semantic(doc: dict[str, Any]) -> None:
        (metric,) = [m for m in doc["metrics"] if m["name"] == "weekly_hospitalization_rate"]
        metric["filters"] = [weekly_filter if f == WEEKLY else f for f in metric["filters"]]

    _edit(root / "contracts" / f"{DATASET}.odcs.yaml", contract)
    _edit(root / "semantic" / f"{DATASET}.yaml", semantic)
    if live:

        def catalog(doc: dict[str, Any]) -> None:
            doc["licence"] |= {"id": "restricted-for-this-test", "redistribution": False}
            del doc["hosting"]

        _edit(root / "catalog" / f"{DATASET}.yaml", catalog)
    return load_registry(root)


def _held(tmp_path: Path, reg: Registry) -> Path:
    part = tmp_path / "rows.ndjson"
    write_ndjson(part, ROWS)
    lake = tmp_path / "held"
    build_snapshot(lake, reg.get(DATASET), [raw_fetch(f"https://data.cdc.gov/{DATASET}.json", ROWS)], [part])
    return lake


def _lake(tmp_path: Path, reg: Registry) -> Engine:
    return Engine(registry=reg, lake=_held(tmp_path, reg), hub=None, fetch_at_run_time=False)


def _release(tmp_path: Path, reg: Registry) -> Engine:
    out = tmp_path / "release"
    export_public(reg, _held(tmp_path, reg), str(out), run_date="2026-01-08")
    return hub_engine(reg, tmp_path, out, fetch_at_run_time=False)


def _live(tmp_path: Path, reg: Registry) -> Engine:
    def get(url: str) -> Any:
        return raw_fetch(f"https://data.cdc.gov/resource/{DATASET}.json", ROWS)

    return Engine(registry=reg, lake=tmp_path / "none", hub=None, fetch_at_run_time=True, getter=get)


def _answer(engine: Engine, measure: str | None) -> str:
    """The notes of a Michigan influenza hospitalisation answer: the rate, the percent or both."""
    out = tools.get_series(
        engine.registry, engine, condition="FluSurv-NET", locations=["Michigan"], measure=measure,
        source_id=DATASET, fmt="json",
    )  # fmt: skip
    assert isinstance(out, dict) and out["rows"], out
    return str(out)


@pytest.mark.parametrize("path", [_lake, _release, _live], ids=["lake", "release", "live"])
def test_a_percent_warning_reaches_the_answers_that_read_percents(
    tmp_path: Path, path: Callable[[Path, Registry], Engine]
) -> None:
    engine = path(tmp_path, _registry(tmp_path, live=path is _live))
    assert WARNING not in _answer(engine, "rate")
    assert WARNING in _answer(engine, "percent")
    assert WARNING in _answer(engine, None)  # both measures: one of them reads the rows


def test_one_metric_at_a_time_and_hand_written_sql(tmp_path: Path) -> None:
    engine = _lake(tmp_path, _registry(tmp_path))
    rate = engine.query_metric(DATASET, "weekly_hospitalization_rate")
    assert WARNING not in str(rate["caveats"])
    assert WARNING in str(engine.query_metric(DATASET, "percent_admitted_to_icu")["caveats"])
    sql = f"SELECT estimate FROM {DATASET} WHERE data_type = 'Weekly Rate'"  # noqa: S608 - a fixed test query
    assert WARNING in str(
        engine.query_sql(sql)["caveats"]
    )  # hand-written SQL is never read for what it leaves out


@pytest.mark.parametrize(
    "unclear",
    [
        f"({WEEKLY} OR data_type = 'Weekly Rate')",
        "data_type LIKE 'Weekly%'",
        "data_type IN ('Weekly Rate', 'In-Hospital Death')",  # one of the values is in the rule's list
    ],
)
def test_a_filter_that_does_not_clearly_leave_the_rows_out_keeps_the_warning(
    tmp_path: Path, unclear: str
) -> None:
    (tmp_path / "clear").mkdir()
    clear = _lake(
        tmp_path / "clear", _registry(tmp_path / "clear", weekly_filter="data_type IN ('Weekly Rate')")
    )
    assert WARNING not in _answer(clear, "rate")
    assert WARNING in _answer(_lake(tmp_path, _registry(tmp_path, weekly_filter=unclear)), "rate")


def test_a_failed_error_check_is_carried_by_every_answer(tmp_path: Path) -> None:
    engine = _lake(tmp_path, _registry(tmp_path, error_rule=True))
    notes = _answer(engine, "rate")
    assert FAILURE in notes and WARNING not in notes


@pytest.mark.parametrize(
    ("applies_to", "severity", "why"),
    [
        ({"nothing": ["x"]}, "warn", "not a column"),
        ({"kind": ["Rates"]}, "warn", "enum doesn't list"),
        ({"kind": []}, "warn", "list of the values"),
        ({"kind": "Percent"}, "warn", "list of the values"),
        ({}, "warn", "maps columns"),
        (["kind"], "warn", "maps columns"),
        ({"kind": ["Percent"]}, "error", "for a warn rule"),
    ],
)
def test_a_bad_applies_to_is_refused_when_the_contract_loads(
    applies_to: Any, severity: str, why: str
) -> None:
    rule = {
        "id": "some_rule", "type": "sql", "dimension": "accuracy", "severity": severity, "mustBe": 0,
        "description": "Toy.", "query": "SELECT COUNT(*) FROM {object} WHERE kind = 'Percent'",
        "customProperties": [{"property": "appliesTo", "value": applies_to}],
    }  # fmt: skip
    column = {"name": "kind", "enum": [{"value": "Percent"}, {"value": "Rate"}]}
    with pytest.raises(QualityRuleInvalid, match=why):
        parse_rules({"schema": [{"properties": [column], "quality": [rule]}]}, "toy")
