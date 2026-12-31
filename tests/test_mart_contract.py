"""`make contracts` writes a plain mart contract for a source that has none by hand (mart_contract.py)."""

from __future__ import annotations

import json
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

from health_data_registry import mart_contract, odcs_schema
from health_data_registry import transform_gen as tg
from health_data_registry.registry import Contract, load_registry, load_yaml, parse_contract
from health_data_registry.source_config import DOCUMENT_FIELDS
from tests.conftest import CONTRACT as TOY_CONTRACT
from tests.conftest import write_registry
from tests.model_completeness_helpers import REPO, binding_problems

REGISTRY = load_registry(REPO)
MODELS = tg.model_contracts(REPO)
CHECKER = odcs_schema.validator(odcs_schema.load_schema())
CONTRACT = Path("contracts/models/fct_toy_cases.odcs.yaml")
SQL = Path("transform/models/marts/fct_toy_cases.sql")
SCHEMA = SQL.with_suffix(".yml")
# Where the plain mart and the hand-written one differ in whether a source column is required, and why.
REQUIRED_DIFFERS = {
    # place_key is written on every row of a source with one fixed place; these marts' own say it may be empty,
    # since a ZIP code's row is about part of the city and takes no key (placeKeyWhere).
    "fct_detroit_dhd_measles_cases.place_key",
    "fct_detroit_dhd_measles_vaccination.place_key",
}


def _plain(dataset_id: str) -> tuple[Contract, str]:
    """A source's plain mart as `make contracts` would fill it, whether or not it has a hand-written one."""
    ds = REGISTRY.get(dataset_id)
    path = tg.MODEL_CONTRACTS / f"fct_{dataset_id}.odcs.yaml"
    text = mart_contract.mart_text(ds, ds.contract.version)
    contract = parse_contract(load_yaml(text), expected_id=f"fct_{dataset_id}")
    models, files = tg.filled_contracts(REGISTRY, [(path, contract)], {path: text})
    return models[0][1], files[path]


def _by_source_field(contract: Contract) -> dict[str, dict[str, Any]]:
    """A mart's passed-through columns, by the column each reads."""
    return {
        str(tg._custom_props(p).get("sourceField") or p["name"]): dict(p)
        for p in tg._mart_properties(contract)
        if tg.DERIVED_BY not in tg._custom_props(p)
    }


@pytest.mark.parametrize("dataset_id", sorted(d.id for d in tg.modelled(REGISTRY) if not tg.is_private(d)))
def test_every_source_could_have_a_plain_mart(dataset_id: str) -> None:
    ds = REGISTRY.get(dataset_id)
    contract, text = _plain(dataset_id)
    doc = json.loads(json.dumps(load_yaml(text), default=str))
    assert [e.message for e in CHECKER.iter_errors(doc)] == []
    sql = tg.mart_sql(contract, f"contracts/models/{contract.id}.odcs.yaml", REGISTRY)
    tg.mart_tests(contract)
    assert binding_problems(ds, contract, sql) == []

    plain = _by_source_field(contract)
    kept = [p for p in ds.contract.raw["schema"][0]["properties"] if p["name"] not in DOCUMENT_FIELDS]
    for source in kept:
        column = plain[source["name"]]
        same = ("name", "physicalType", "logicalType", "primaryKey", "primaryKeyPosition", "enum", "examples")
        assert {k: column.get(k) for k in same} == {k: source.get(k) for k in same}
    assert tg.primary_key(contract) == tg.primary_key(ds.contract)
    grain = "dataGranularityDescription"
    assert contract.raw["schema"][0].get(grain) == ds.contract.raw["schema"][0].get(grain)

    for _path, hand in MODELS:
        if tg.mart_source(hand) != dataset_id or tg.mart_input(hand) != f"int_{dataset_id}":
            continue
        for field, theirs in _by_source_field(hand).items():
            if (mine := plain.get(field)) is None:
                continue
            assert mine["physicalType"] == theirs["physicalType"], f"{hand.id}.{field}"
            if f"{hand.id}.{theirs['name']}" not in REQUIRED_DIFFERS:
                assert mine["required"] == theirs["required"], f"{hand.id}.{field}"


def test_only_a_source_with_no_hand_written_mart_gets_one_written() -> None:
    models, texts = mart_contract.with_default_marts(REGISTRY, MODELS)
    generated = {path for path, _c in MODELS if tg.is_generated(REPO / path)}
    assert set(texts) == generated
    by_hand = [(path, c) for path, c in MODELS if path not in generated]
    assert [(path, c) for path, c in models if path not in generated] == by_hand


def test_an_optional_number_has_a_status_beside_it_and_a_bound_has_none() -> None:
    names = [p["name"] for p in tg._mart_properties(_plain("cdc_nhsn_ar_hai")[0])]
    assert names[names.index("percent_resistant") + 1] == "percent_resistant_status"
    assert names[-3:] == ["snapshot_id", "raw_sha256", "place_key"]
    bounds = mart_contract._bounds(REGISTRY.get("ahead_ehe_indicators"))
    assert bounds
    names = [p["name"] for p in tg._mart_properties(_plain("ahead_ehe_indicators")[0])]
    assert bounds <= set(names)
    assert not {f"{b}_status" for b in bounds} & set(names)


@pytest.fixture
def toy_root(tmp_path: Path) -> Path:
    """A registry of one toy source with no mart, and an empty dbt project."""
    (tmp_path / "transform/models/marts").mkdir(parents=True)
    (tmp_path / "transform/dbt_project.yml").write_text("name: toy\n", encoding="utf-8")
    return write_registry(tmp_path)


def _make(root: Path, *args: str) -> int:
    return tg.main([*args, "--root", str(root)])


def _by_hand(toy_root: Path) -> Path:
    """A hand-written mart of the toy source, under another name."""
    path = toy_root / "transform/models/marts/fct_toy_by_hand.sql"
    path.write_text("select * from {{ ref('int_toy_cases') }}\n", encoding="utf-8")
    return path


def test_a_plain_mart_is_written_and_a_hand_written_one_replaces_it(
    toy_root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _make(toy_root, "--check") == 1
    assert f"out of date: {CONTRACT}" in capsys.readouterr().err
    assert _make(toy_root) == 0
    assert tg.is_generated(toy_root / CONTRACT)
    assert (toy_root / CONTRACT).read_text(encoding="utf-8").splitlines()[1] == mart_contract.TAKE_OVER
    assert (toy_root / SQL).is_file()
    assert _make(toy_root, "--check") == 0

    hand = _by_hand(toy_root)
    by_hand = hand.read_bytes()
    capsys.readouterr()
    assert _make(toy_root, "--check") == 1
    said = capsys.readouterr().err
    assert all(f"out of date: {p}" in said for p in (CONTRACT, SQL, SCHEMA))
    assert _make(toy_root) == 0
    assert not any((toy_root / p).exists() for p in (CONTRACT, SQL, SCHEMA))
    assert hand.read_bytes() == by_hand


def test_a_contract_taken_over_by_hand_is_left_as_it_is(toy_root: Path) -> None:
    assert _make(toy_root) == 0
    lines = (toy_root / CONTRACT).read_text(encoding="utf-8").splitlines(keepends=True)
    by_hand = "".join(lines[2:]).replace("Fact - ", "My fact - ").encode()
    (toy_root / CONTRACT).write_bytes(by_hand)
    assert _make(toy_root) == 0
    assert (toy_root / CONTRACT).read_bytes() == by_hand
    assert _make(toy_root, "--check") == 0


def test_a_plain_mart_of_a_source_that_is_gone_is_deleted(toy_root: Path) -> None:
    assert _make(toy_root) == 0
    gone = toy_root / "contracts/models/fct_gone.odcs.yaml"
    gone.write_text(
        (toy_root / CONTRACT).read_text(encoding="utf-8").replace("toy_cases", "gone"), encoding="utf-8"
    )
    assert _make(toy_root) == 0
    assert not gone.exists()
    assert (toy_root / CONTRACT).is_file()


def _view_of_the_plain_mart(toy_root: Path) -> None:
    doc = load_yaml((toy_root / CONTRACT).read_text(encoding="utf-8"))
    schema = doc["schema"][0]
    doc["id"] = schema["name"] = schema["physicalName"] = "toy_view"
    custom = {p["property"]: p["value"] for p in schema["customProperties"] if p["property"] != "source"}
    custom["view"] = {"model": "fct_toy_cases"}
    schema["customProperties"] = [{"property": k, "value": v} for k, v in custom.items()]
    (toy_root / "contracts/models/toy_view.odcs.yaml").write_text(yaml.safe_dump(doc), encoding="utf-8")


def _hand_written_sql_over_the_plain_mart(toy_root: Path) -> None:
    (toy_root / "transform/models/marts/reads_it.sql").write_text(
        "select * from {{ ref('fct_toy_cases') }}\n"
    )


def _product_port_on_the_plain_mart(toy_root: Path) -> None:
    (toy_root / "contracts/products").mkdir()
    (toy_root / "contracts/products/toy.odps.yaml").write_text("inputPorts: [{contractId: fct_toy_cases}]\n")


@pytest.mark.parametrize(
    "reader",
    [_view_of_the_plain_mart, _hand_written_sql_over_the_plain_mart, _product_port_on_the_plain_mart],
)
def test_a_plain_mart_still_read_is_not_deleted(
    toy_root: Path, capsys: pytest.CaptureFixture[str], reader: Callable[[Path], None]
) -> None:
    assert _make(toy_root) == 0
    reader(toy_root)
    _by_hand(toy_root)
    capsys.readouterr()
    for args in (["--check"], []):
        assert _make(toy_root, *args) == 1
        assert f"make contracts stopped: {CONTRACT} is no longer generated" in capsys.readouterr().err
    assert (toy_root / CONTRACT).is_file()


@pytest.mark.parametrize(("committed", "kept"), [("9.0.0", "9.0.0"), ("0.0.1", "0.1.0")])
def test_the_version_is_the_sources_unless_the_committed_mart_is_higher(
    toy_root: Path, committed: str, kept: str
) -> None:
    registry = load_registry(toy_root)
    (toy_root / CONTRACT).parent.mkdir(parents=True)
    (toy_root / CONTRACT).write_text(
        mart_contract.mart_text(registry.get("toy_cases"), committed), encoding="utf-8"
    )
    _models, texts = mart_contract.with_default_marts(registry, tg.model_contracts(toy_root))
    assert load_yaml(texts[CONTRACT])["version"] == kept


def test_a_column_a_plain_mart_adds_is_refused_in_a_source(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mart_contract, "_PROVENANCE_COLUMNS", (("year", "_snapshot_id", "Twice."),))
    with pytest.raises(ValueError, match="column year is one a plain mart adds"):
        mart_contract.mart_text(REGISTRY.get("cdc_abcs_pneumococcal"), "0.1.0")


def test_a_source_that_declares_no_place_is_refused_with_what_to_declare(tmp_path: Path) -> None:
    head, rest = TOY_CONTRACT.split("      - property: conformedDimensions\n")
    contract = head + "    properties:\n" + rest.split("    properties:\n")[1]
    registry = load_registry(write_registry(tmp_path, contract=contract))
    with pytest.raises(ValueError, match="declare conformedDimensions.place"):
        mart_contract.mart_text(registry.get("toy_cases"), "0.1.0")


def test_a_source_other_models_join_to_is_refused_with_the_dimension_to_write(
    toy_root: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    area = load_registry(toy_root).get("toy_cases").entry.research_areas[0]
    monkeypatch.setattr(mart_contract, "_DIMENSIONS", {area})
    assert _make(toy_root) == 1
    assert "contracts/models/dim_toy_cases.odcs.yaml" in capsys.readouterr().err
    assert not (toy_root / CONTRACT).exists()


def test_a_status_claims_only_that_no_number_was_read() -> None:
    column = next(
        p
        for p in tg._mart_properties(_plain("cdc_nhsn_ar_hai")[0])
        if p["name"] == "percent_resistant_status"
    )
    said = json.dumps(tg._custom_props(column)[tg.DERIVED_BY])
    assert "no number read" in said and "not published" not in said


def test_a_copy_with_no_dbt_project_keeps_the_plain_marts_it_holds(toy_root: Path) -> None:
    """Its hand-written marts can't be seen there, so nothing says a committed plain mart is no longer made."""
    assert _make(toy_root) == 0
    shutil.rmtree(toy_root / "transform")
    read = tg.model_contracts(toy_root)
    assert [path for path, _c in read] == [CONTRACT]
    assert mart_contract.with_default_marts(load_registry(toy_root), read) == (read, {})
    assert mart_contract.stale_contracts(toy_root, {}) == []
