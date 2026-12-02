"""Every catalogued dataset has dbt models on each layer: staging, intermediate and a mart (docs/dev/README.md).

The maintainer's decisions of 2 Dec 2026: every stored source needs dbt models and a mart, and live-only sources
(licence redistribution: false, hard rule 10) get the same models, run in memory on each live read. So a new
source's pull request ships stg_<id>, int_<id> and a mart in transform/models/marts/ that reads int_<id> (one mart
may read several sources, as fct_cdc_lyme_county does for CDC's three Lyme tables).

The only way past this check is an entry in EXCEPTIONS below, with its reason. A "pending" entry names the issue or
pull request that brings the models, and fails as soon as those models exist, so the list only shrinks.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import pytest

from health_data_registry.registry import load_registry

REPO = Path(__file__).resolve().parents[1]
MODELS = REPO / "transform" / "models"


@dataclass(frozen=True)
class ModelException:
    kind: Literal["pending", "exempt"]
    reason: str


_LIVE = (
    "live-only (licence redistribution: false); its in-memory dbt models for live reads come from the live-models "
    "builder's pull request, not yet open (#283: live sources run the same compiled SQL and checks)"
)
_ABSTRACTS = (
    "private-store abstract index; its models are being built on branch feat/abstracts-dbt, pull request not yet "
    "open (#283)"
)
_MARTS_A = "staging and intermediate exist; its mart is being built on branch feat/marts-a, pull request not yet open (#283)"

# The one place an exception is declared. "pending": the models are on their way (the reason names the issue or
# pull request); "exempt": the dataset never gets them, with the maintainer's reason. Nothing is exempt today.
EXCEPTIONS: dict[str, ModelException] = {
    "who_gho_tb_incidence": ModelException("pending", _LIVE),
    "detroit_dhd_covid_archive_daily": ModelException("pending", _LIVE),
    "detroit_dhd_epi_annual": ModelException("pending", _LIVE),
    "detroit_dhd_resp_ed_weekly": ModelException("pending", _LIVE),
    "mdhhs_measles_county": ModelException("pending", _LIVE),
    "apic_abstracts": ModelException("pending", _ABSTRACTS),
    "icid_abstracts": ModelException("pending", _ABSTRACTS),
    "idweek_abstracts": ModelException("pending", _ABSTRACTS),
    "shea_abstracts": ModelException("pending", _ABSTRACTS),
    "cdc_nndss_weekly": ModelException("pending", _MARTS_A),
    "cdc_nrevss_positivity": ModelException("pending", _MARTS_A),
    "cdc_nssp_ed_trajectories": ModelException("pending", _MARTS_A),
    "cdc_respnet": ModelException("pending", _MARTS_A),
}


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


CATALOGUED = sorted(load_registry(REPO).datasets)


@pytest.mark.parametrize("dataset_id", CATALOGUED)
def test_every_catalogued_dataset_has_staging_intermediate_and_a_mart(dataset_id: str) -> None:
    missing = missing_layers(dataset_id)
    exception = EXCEPTIONS.get(dataset_id)
    if exception is None:
        assert not missing, (
            f"{dataset_id} has no {', '.join(missing)} model: a new source ships stg_{dataset_id}, "
            f"int_{dataset_id} (make contracts) and a mart in transform/models/marts/ that reads int_{dataset_id}, "
            "or declares an exception with its reason in EXCEPTIONS (tests/test_model_completeness.py)"
        )
    elif exception.kind == "pending":
        assert missing, f"{dataset_id} now has every layer: remove its pending entry from EXCEPTIONS"


@pytest.mark.parametrize("dataset_id", sorted(EXCEPTIONS))
def test_every_exception_is_catalogued_and_gives_its_reason(dataset_id: str) -> None:
    exception = EXCEPTIONS[dataset_id]
    assert dataset_id in CATALOGUED, f"{dataset_id} is not catalogued: remove it from EXCEPTIONS"
    assert exception.kind in ("pending", "exempt")
    assert exception.reason.strip(), f"{dataset_id}: an exception says why"
    if exception.kind == "pending":
        assert re.search(r"#\d+", exception.reason), f"{dataset_id}: a pending entry names its issue or PR"


def test_a_mart_counts_only_when_it_reads_the_intermediate_model(tmp_path: Path) -> None:
    for layer in ("staging", "intermediate", "marts"):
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
