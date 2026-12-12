"""Every catalogued dataset has dbt models on each layer: staging, intermediate and a mart (docs/dev/README.md).

The maintainer's decisions of 2 Dec 2026: every stored source needs dbt models and a mart, and live-only sources
(licence redistribution: false, hard rule 10) get the same models, run in memory on each live read. So a new
source's pull request ships stg_<id>, int_<id> and a mart in transform/models/marts/ that reads int_<id> with
ref() (one mart may read several sources).

Each such mart is keyed to the conformed dimensions (ADR 0020): its model contract declares conformedDimensions
(place, condition and time; transform_gen.conformed_dimensions), with condition on the catalog's condition column
and time on the semantic model's time dimension.

The only way past this check is the source's own catalog entry: `dbt_models` with its status and reason
(registry.DbtModels). A "pending" entry names the issue or pull request bringing the models and fails as soon as
those models exist, so the declarations only shrink. Nothing about any source is written here.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from health_data_registry import transform_gen as tg
from health_data_registry.registry import Dataset, DbtModels, load_registry, parse_contract

REPO = Path(__file__).resolve().parents[1]
MODELS = REPO / "transform" / "models"
LAYERS = ("staging", "intermediate", "marts")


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


def unkeyed(ds: Dataset, root: Path = REPO) -> list[str]:
    """What keeps a dataset's marts from being keyed to the conformed dimensions (ADR 0020): a mart with no model
    contract or no conformedDimensions, a condition bound to a column other than the catalog's condition column,
    or time bound to a column other than the semantic model's time dimension."""
    problems = []
    time_columns = {d.column for d in ds.semantic.dimensions if d.type == "time"}
    named = {d.name: d.column for d in ds.semantic.dimensions}
    condition_column = named.get(str(ds.entry.conditions.dimension), ds.entry.conditions.dimension)
    for sql in marts_reading(ds.id, root / "transform" / "models"):
        path = root / tg.MODEL_CONTRACTS / f"{sql.stem}.odcs.yaml"
        if not path.is_file():
            problems.append(f"{sql.stem} has no model contract")
            continue
        contract = parse_contract(yaml.safe_load(path.read_text(encoding="utf-8")), expected_id=sql.stem)
        bound = tg.conformed_dimensions(contract)
        if bound is None:
            problems.append(f"{sql.stem} declares no conformedDimensions")
            continue
        # A mart reading a period model names that model's columns: trace them to int_<id>'s own.
        read = re.search(r"""ref\(\s*['"](int_[a-z0-9_]+)['"]\s*\)""", sql.read_text(encoding="utf-8"))
        lineage = tg.period_lineage(ds).get(read.group(1) if read else "", {})
        source_of = {c.name: lineage.get(c.source_field, c.source_field) for c in contract.columns}
        condition, time = bound["condition"].get("column"), bound["time"].get("column")
        # The catalog names the condition's semantic dimension; the mart reads that dimension's column.
        if ds.entry.conditions.dimension and source_of.get(str(condition)) != condition_column:
            problems.append(f"{sql.stem}: condition is not the catalog's condition column")
        if time_columns and source_of.get(str(time)) not in time_columns:
            problems.append(f"{sql.stem}: time is not the semantic model's time dimension")
    return problems


REGISTRY = load_registry(REPO)


@pytest.mark.parametrize("dataset_id", sorted(REGISTRY.datasets))
def test_every_catalogued_dataset_has_staging_intermediate_and_a_keyed_mart(dataset_id: str) -> None:
    ds = REGISTRY.get(dataset_id)
    missing = missing_layers(dataset_id)
    problems = [f"no {layer} model" for layer in missing] + ([] if missing else unkeyed(ds))
    if ds.entry.dbt_models is None:
        assert not problems, (
            f"{dataset_id}: {'; '.join(problems)}. A new source ships stg_{dataset_id}, int_{dataset_id} (make "
            f"contracts) and a mart reading int_{dataset_id} whose contract declares conformedDimensions, or its "
            "catalog entry declares dbt_models with its status and reason"
        )
    elif ds.entry.dbt_models.status == "pending":
        assert problems, (
            f"{dataset_id} now has every layer ({', '.join(LAYERS)}) and a keyed mart: remove dbt_models from its "
            "catalog entry"
        )


def test_a_mart_counts_only_when_it_reads_the_intermediate_model(tmp_path: Path) -> None:
    for layer in LAYERS:
        (tmp_path / layer).mkdir()
    (tmp_path / "staging" / "stg_toy.sql").write_text("select 1", encoding="utf-8")
    (tmp_path / "intermediate" / "int_toy.sql").write_text("select 1", encoding="utf-8")
    assert missing_layers("toy", tmp_path) == ["marts"]
    # A mart that reads another source whose id starts the same way doesn't count.
    (tmp_path / "marts" / "fct_toy_two.sql").write_text(
        "select * from {{ ref('int_toy_two') }}", encoding="utf-8"
    )
    assert missing_layers("toy", tmp_path) == ["marts"]
    # A mart that reads the source's generated period model counts as the source's mart.
    (tmp_path / "marts" / "fct_toy_annual.sql").write_text(
        "select * from {{ ref('int_toy_by_year') }}", encoding="utf-8"
    )
    assert missing_layers("toy", tmp_path) == []
    assert [p.name for p in marts_reading("toy", tmp_path)] == ["fct_toy_annual.sql"]
    (tmp_path / "marts" / "fct_toy.sql").write_text('select * from {{ ref( "int_toy" ) }}', encoding="utf-8")
    assert missing_layers("toy", tmp_path) == []
    assert [p.name for p in marts_reading("toy", tmp_path)] == ["fct_toy.sql", "fct_toy_annual.sql"]
    (tmp_path / "staging" / "stg_toy.sql").unlink()
    assert missing_layers("toy", tmp_path) == ["staging"]


@pytest.mark.parametrize(
    "declared",
    [
        {"status": "pending", "reason": "being built"},
        {"status": "pending", "reason": "being built", "tracked_in": "PR 12"},
        {"status": "exempt", "reason": "  "},
        {"status": "later", "reason": "being built", "tracked_in": "#12"},
    ],
)
def test_a_declaration_gives_its_reason_and_a_pending_one_its_tracker(declared: dict[str, str]) -> None:
    with pytest.raises(ValidationError):
        DbtModels.model_validate(declared)
    DbtModels.model_validate({"status": "pending", "reason": "being built", "tracked_in": "#12"})
    DbtModels.model_validate({"status": "exempt", "reason": "a maintainer's decision"})


def _one_mart(tmp_path: Path, contract_text: str | None) -> Path:
    """A root holding only the NHSN mart's SQL, with the given model contract text (or none)."""
    name = "fct_cdc_nhsn_ar_hai"
    marts = tmp_path / "transform" / "models" / "marts"
    marts.mkdir(parents=True)
    (marts / f"{name}.sql").write_text((MODELS / "marts" / f"{name}.sql").read_text(encoding="utf-8"))
    if contract_text is not None:
        (tmp_path / tg.MODEL_CONTRACTS).mkdir(parents=True)
        (tmp_path / tg.MODEL_CONTRACTS / f"{name}.odcs.yaml").write_text(contract_text, encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize(
    ("old", "new", "problem"),
    [
        (None, None, "has no model contract"),
        (
            "- property: conformedDimensions",
            "- property: conformedDimensionsLater",
            "declares no conformedDimensions",
        ),
        ("condition: {column: phenotype", "condition: {column: place", "condition is not the catalog's"),
        ("time: {column: year", "time: {column: place", "time is not the semantic model's"),
    ],
)
def test_a_mart_is_keyed_to_the_conformed_dimensions(
    tmp_path: Path, old: str | None, new: str | None, problem: str
) -> None:
    ds = REGISTRY.get("cdc_nhsn_ar_hai")
    text = (REPO / tg.MODEL_CONTRACTS / "fct_cdc_nhsn_ar_hai.odcs.yaml").read_text(encoding="utf-8")
    assert unkeyed(ds) == []
    if old is None:
        root = _one_mart(tmp_path, None)
    else:
        assert old in text
        root = _one_mart(tmp_path, text.replace(old, str(new)))
    assert any(problem in p for p in unkeyed(ds, root))
