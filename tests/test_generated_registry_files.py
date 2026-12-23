"""A dataset's facts are written once (catalog, contract, semantic model); `make contracts` writes every copy."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from health_data_registry import product
from health_data_registry import transform_gen as tg
from health_data_registry.registry import load_registry, load_yaml
from tests.conftest import CATALOG, CONTRACT, SEMANTIC

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """The real registry's hand-written folders, to change."""
    for d in ("catalog", "contracts", "semantic", "control_plane", "config"):
        shutil.copytree(REPO / d, tmp_path / d)
    return tmp_path


def test_a_new_dataset_needs_only_its_three_files(root: Path) -> None:
    before = tg.generate(load_registry(root))
    labels = "conditions: {dimension: condition, labels: [Toy fever], source: Toy codebook}\n"
    (root / "catalog/toy_cases.yaml").write_text(CATALOG + labels, encoding="utf-8")
    (root / "contracts/toy_cases.odcs.yaml").write_text(CONTRACT, encoding="utf-8")
    (root / "semantic/toy_cases.yaml").write_text(SEMANTIC, encoding="utf-8")
    after = tg.generate(load_registry(root))

    assert {p.name for p in after.keys() - before.keys()} == {
        f"{layer}_toy_cases.{kind}" for layer in ("stg", "int") for kind in ("sql", "yml")
    }
    changed = {p for p, text in before.items() if after[p] != text}
    assert {product.PRODUCT_FILE, tg.SOURCES_FILE, tg.UNMAPPED_LABELS, tg.DIM_CONDITION} <= changed
    ports = {p["name"]: p for p in load_yaml(after[product.PRODUCT_FILE])["outputPorts"]}
    assert ports.pop("toy_cases") == {
        "name": "toy_cases",
        "description": "Toy notifiable condition cases by state and year",  # no summary, so its title
        "type": "tables",
        "version": "0.1.0",
        "contractId": "toy_cases",
        "customProperties": [{"property": "hosted", "value": True}],
    }
    assert list(ports.values()) == load_yaml(before[product.PRODUCT_FILE])["outputPorts"]


def test_a_listed_sources_port_gives_its_tier_and_a_private_store_has_none() -> None:
    registry = load_registry(REPO)
    ports = {p["name"]: p for p in product.hub_ports(registry)}
    assert ports["who_gho_tb_incidence"]["customProperties"] == [
        {"property": "hosted", "value": False},
        {"property": "tier", "value": "live"},
    ]
    assert not {ds.id for ds in registry if ds.entry.private_store} & ports.keys()


def test_a_mart_column_keeps_its_source_columns_type() -> None:
    """A mart's contract repeats the type of each source column it passes on: the copies may never differ."""
    registry = load_registry(REPO)
    for _path, contract in tg.model_contracts(REPO):
        if (source := tg.mart_source(contract)) is None:
            continue
        columns = {p["name"]: p for p in registry.get(source).contract.raw["schema"][0]["properties"]}
        for prop in contract.raw["schema"][0]["properties"]:
            custom = {c["property"]: c.get("value") for c in prop.get("customProperties") or []}
            of = columns.get(custom.get("sourceField") or prop["name"])
            if of is not None and tg.DERIVED_BY not in custom:
                for key in ("physicalType", "logicalType", "required"):
                    assert prop.get(key) == of.get(key), f"{contract.id}.{prop['name']} {key}"
