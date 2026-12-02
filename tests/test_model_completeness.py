"""Every catalogued dataset has dbt models on each layer: staging, intermediate and a mart (docs/dev/README.md).

The maintainer's decisions of 2 Dec 2026: every stored source needs dbt models and a mart, and live-only sources
(licence redistribution: false, hard rule 10) get the same models, run in memory on each live read. So a new
source's pull request ships stg_<id>, int_<id> and a mart in transform/models/marts/ that reads int_<id> (one mart
may read several sources, as fct_cdc_lyme_county does for CDC's three Lyme tables).

The only way past this check is the source's own catalog entry: `dbt_models` with its status and reason
(registry.DbtModels). A "pending" entry names the issue or pull request bringing the models and fails as soon as
those models exist, so the declarations only shrink. Nothing about any source is written here.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from health_data_registry.registry import DbtModels, load_registry

REPO = Path(__file__).resolve().parents[1]
MODELS = REPO / "transform" / "models"
LAYERS = ("staging", "intermediate", "marts")


def missing_layers(dataset_id: str, models: Path = MODELS) -> list[str]:
    """The layers a dataset has no model on: staging (stg_<id>), intermediate (int_<id>), and marts (any model in
    marts/ whose SQL reads int_<id> with ref())."""
    missing = []
    if not (models / "staging" / f"stg_{dataset_id}.sql").is_file():
        missing.append("staging")
    if not (models / "intermediate" / f"int_{dataset_id}.sql").is_file():
        missing.append("intermediate")
    reads = re.compile(r"""ref\(\s*['"]int_""" + re.escape(dataset_id) + r"""['"]\s*\)""")
    if not any(reads.search(p.read_text(encoding="utf-8")) for p in (models / "marts").rglob("*.sql")):
        missing.append("marts")
    return missing


REGISTRY = load_registry(REPO)


@pytest.mark.parametrize("dataset_id", sorted(REGISTRY.datasets))
def test_every_catalogued_dataset_has_staging_intermediate_and_a_mart(dataset_id: str) -> None:
    missing = missing_layers(dataset_id)
    declared = REGISTRY.get(dataset_id).entry.dbt_models
    if declared is None:
        assert not missing, (
            f"{dataset_id} has no {', '.join(missing)} model: a new source ships stg_{dataset_id}, "
            f"int_{dataset_id} (make contracts) and a mart in transform/models/marts/ that reads int_{dataset_id}, "
            "or its catalog entry declares dbt_models with its status and reason"
        )
    elif declared.status == "pending":
        assert missing, (
            f"{dataset_id} now has every layer ({', '.join(LAYERS)}): remove dbt_models from its catalog entry"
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
    (tmp_path / "marts" / "fct_toy.sql").write_text('select * from {{ ref( "int_toy" ) }}', encoding="utf-8")
    assert missing_layers("toy", tmp_path) == []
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
