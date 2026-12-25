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

from pathlib import Path

import pytest
from pydantic import ValidationError

from health_data_registry import transform_gen as tg
from health_data_registry.registry import DbtModels, load_registry
from tests.model_completeness_helpers import MODELS, REPO, marts_reading, missing_layers, unkeyed

LAYERS = ("staging", "intermediate", "marts")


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
