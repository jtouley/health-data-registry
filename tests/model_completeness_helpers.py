"""What tests/test_model_completeness.py and tests/test_mart_contract.py both check of a source's marts."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

from health_data_registry import transform_gen as tg
from health_data_registry.registry import Contract, Dataset, parse_contract

REPO = Path(__file__).resolve().parents[1]
MODELS = REPO / "transform" / "models"


# The conformed dimensions themselves (ADR 0020): built from many sources (dim_place lists the counties the Census
# load names), never one source's mart, so they are not checked as one.
CONFORMED_DIMENSIONS = frozenset({"dim_place"})


def marts_reading(dataset_id: str, models: Path = MODELS) -> list[Path]:
    """Every mart model whose SQL reads int_<id>, or one of its generated period models int_<id>_by_<period>, with
    ref(): a mart reading a period model (sourceModel) is still that source's mart and is checked the same way."""
    reads = re.compile(r"""ref\(\s*['"]int_""" + re.escape(dataset_id) + r"""(_by_[a-z0-9_]+)?['"]\s*\)""")
    return [
        p
        for p in sorted((models / "marts").rglob("*.sql"))
        if p.stem not in CONFORMED_DIMENSIONS and reads.search(p.read_text(encoding="utf-8"))
    ]


def missing_layers(dataset_id: str, models: Path = MODELS) -> list[str]:
    """The layers a dataset has no model on: staging (stg_<id>), intermediate (int_<id>), and marts (any model in
    marts/ whose SQL reads int_<id> with ref())."""
    missing = []
    if not (models / "staging" / f"stg_{dataset_id}.sql").is_file():
        missing.append("staging")
    if not (models / "intermediate" / f"int_{dataset_id}.sql").is_file():
        missing.append("intermediate")
    if not marts_reading(dataset_id, models):
        missing.append("marts")
    return missing


def binding_problems(ds: Dataset, contract: Contract, sql: str) -> list[str]:
    """What keeps one mart (its contract and SQL) from being keyed to the conformed dimensions (ADR 0020): no
    conformedDimensions, a condition bound to a column other than the catalog's condition column, or time bound to a
    column other than the semantic model's time dimension."""
    bound = tg.conformed_dimensions(contract)
    if bound is None:
        return [f"{contract.id} declares no conformedDimensions"]
    time_columns = {d.column for d in ds.semantic.dimensions if d.type == "time"}
    named = {d.name: d.column for d in ds.semantic.dimensions}
    condition_column = named.get(str(ds.entry.conditions.dimension), ds.entry.conditions.dimension)
    # A mart reading a period model names that model's columns: trace them to int_<id>'s own.
    read = re.search(r"""ref\(\s*['"](int_[a-z0-9_]+)['"]\s*\)""", sql)
    lineage = tg.period_lineage(ds).get(read.group(1) if read else "", {})
    source_of = {c.name: lineage.get(c.source_field, c.source_field) for c in contract.columns}
    condition, time = bound["condition"].get("column"), bound["time"].get("column")
    problems = []
    # The catalog names the condition's semantic dimension; the mart reads that dimension's column.
    if ds.entry.conditions.dimension and source_of.get(str(condition)) != condition_column:
        problems.append(f"{contract.id}: condition is not the catalog's condition column")
    if time_columns and source_of.get(str(time)) not in time_columns:
        problems.append(f"{contract.id}: time is not the semantic model's time dimension")
    return problems


def unkeyed(ds: Dataset, root: Path = REPO) -> list[str]:
    """What keeps a dataset's marts from being keyed to the conformed dimensions: a mart with no model contract, or
    one of binding_problems."""
    problems = []
    for sql in marts_reading(ds.id, root / "transform" / "models"):
        path = root / tg.MODEL_CONTRACTS / f"{sql.stem}.odcs.yaml"
        if not path.is_file():
            problems.append(f"{sql.stem} has no model contract")
            continue
        contract = parse_contract(yaml.safe_load(path.read_text(encoding="utf-8")), expected_id=sql.stem)
        problems += binding_problems(ds, contract, sql.read_text(encoding="utf-8"))
    return problems
