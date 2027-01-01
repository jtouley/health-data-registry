"""A dataset's facts are written once (catalog, contract, semantic model); `make contracts` writes every copy."""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml

from health_data_registry import product
from health_data_registry import transform_gen as tg
from health_data_registry.registry import Contract, load_registry, load_yaml, parse_contract
from tests.conftest import CATALOG, CONTRACT, SEMANTIC, write_registry
from tests.registry_helpers import copy_datasets

REPO = Path(__file__).resolve().parents[1]
STI = Path("contracts/products/sti.odps.yaml")
VIEW = Path("contracts/models/sti_nndss_weekly.odcs.yaml")
MART = Path("contracts/models/fct_cdc_nndss_weekly.odcs.yaml")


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
        "toy_cases_values_are_read.sql",
        *(f"{layer}_toy_cases.{kind}" for layer in ("stg", "int") for kind in ("sql", "yml")),
        # Its place labels are resolved once, with no code added (CONTRACT names a place column).
        *(f"int_toy_cases_place_keys.{kind}" for kind in ("sql", "yml")),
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


def test_a_pass_of_the_generator_reads_the_model_contracts_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Parsing every model contract for each source that needs one was most of the generator's time. A new caller
    inside generate() that leaves them out would still write the right files, only slowly, so this counts."""
    registry, real = load_registry(REPO), tg.model_contracts
    reads: list[Path] = []

    def counted(root: Path) -> list[tuple[Path, Contract]]:
        reads.append(root)
        return real(root)

    monkeypatch.setattr(tg, "model_contracts", counted)  # a patched package also gets a real generate()
    tg.generate(registry)
    assert reads == [registry.root]


def test_a_listed_sources_port_gives_its_tier_and_a_private_store_has_none() -> None:
    registry = load_registry(REPO)
    ports = {p["name"]: p for p in product.hub_ports(registry)}
    assert ports["who_gho_tb_incidence"]["customProperties"] == [
        {"property": "hosted", "value": False},
        {"property": "tier", "value": "live"},
    ]
    assert not {ds.id for ds in registry if ds.entry.private_store} & ports.keys()


def test_a_marts_change_reaches_its_views_and_their_products(root: Path) -> None:
    mart = (root / MART).read_text(encoding="utf-8")
    doc = load_yaml(mart)
    column = next(p for p in doc["schema"][0]["properties"] if p["name"] == "mmwr_week")
    column["description"], doc["version"] = "The week, in new words.", "9.8.7"
    (root / MART).write_text(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True), encoding="utf-8")
    view = load_yaml((root / VIEW).read_text(encoding="utf-8"))
    kept = {p["name"]: p["description"] for p in view["schema"][0]["properties"]}
    (root / VIEW).write_text(
        (root / VIEW).read_text(encoding="utf-8").replace(f"version: {view['version']}", "version: 5.4.3"),
        encoding="utf-8",
    )

    files = tg.generate(load_registry(root))
    columns = {p["name"]: p["description"] for p in load_yaml(files[VIEW])["schema"][0]["properties"]}
    # The view's own column and its where column keep their words; the mart's reach the rest.
    assert columns == {**kept, "mmwr_week": "The week, in new words."}
    assert "The week, in new words." in files[Path("transform/models/marts/sti_nndss_weekly.yml")]
    sti = load_yaml(files[STI])
    assert {p["name"]: p["version"] for p in sti["inputPorts"]}["fct_cdc_nndss_weekly"] == "9.8.7"
    assert {p["name"]: p["version"] for p in sti["outputPorts"]}["sti_nndss_weekly"] == "5.4.3"


def test_a_view_whose_columns_are_not_last_is_refused() -> None:
    models = {c.id: c for _p, c in tg.model_contracts(REPO)}
    text = (REPO / "contracts/models/sti_us_annual.odcs.yaml").read_text(encoding="utf-8")
    doc = load_yaml(text)
    doc["schema"][0]["physicalName"] = doc["schema"][0].pop("physicalName")  # now after the columns
    moved = yaml.safe_dump(doc, sort_keys=False)
    contract = parse_contract(load_yaml(moved), expected_id="sti_us_annual")
    with pytest.raises(ValueError, match="comes last"):
        tg.view_contract_text("x", moved, contract, models["fct_cdc_sti_annual"])


def _declared(contract: Contract) -> dict[str, dict[str, Any]]:
    """Each column's declaration by its name, its customProperties beside its other fields."""
    return {
        p["name"]: {c["property"]: c.get("value") for c in p.get("customProperties") or []} | p
        for p in contract.raw["schema"][0]["properties"]
    }


def test_a_mart_column_keeps_its_source_columns_type() -> None:
    """A mart's contract repeats the type of each source column it passes on: the copies may never differ. The
    source's code lists stay with the source, so a mart that repeats one repeats it exactly."""
    registry = load_registry(REPO)
    for _path, contract in tg.model_contracts(REPO):
        if (source := tg.mart_source(contract)) is None:
            continue
        columns = _declared(registry.get(source).contract)
        for name, column in _declared(contract).items():
            of = columns.get(column.get("sourceField") or name)
            if of is None or tg.DERIVED_BY in column:
                continue
            same = ["physicalType", "logicalType", "required"]
            same += [key for key in ("enum", "flagCodes", "codeList") if key in column]
            assert {k: column.get(k) for k in same} == {k: of.get(k) for k in same}, f"{contract.id}.{name}"


def _edit(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    assert old in text
    path.write_text(text.replace(old, new), encoding="utf-8")


@pytest.fixture
def view_root(tmp_path: Path) -> Path:
    """The real source, mart and view whose column mapping the generator must reject."""
    copy_datasets(tmp_path, "cdc_nndss_weekly")
    (tmp_path / MART.parent).mkdir()
    for path in (MART, VIEW):
        shutil.copyfile(REPO / path, tmp_path / path)
    return tmp_path


@pytest.mark.parametrize("change", ["removed", "renamed"])
def test_a_view_never_loses_a_column_unannounced(
    view_root: Path, capsys: pytest.CaptureFixture[str], change: str
) -> None:
    doc = load_yaml((view_root / MART).read_text(encoding="utf-8"))
    columns = doc["schema"][0]["properties"]
    week = next(p for p in columns if p["name"] == "mmwr_week")
    if change == "removed":
        columns.remove(week)
    else:
        week["name"] = "week_of_year"
    (view_root / MART).write_text(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True), encoding="utf-8")
    before = (view_root / VIEW).read_text(encoding="utf-8")
    assert tg.main(["--root", str(view_root)]) == 1
    said = capsys.readouterr().err
    assert "make contracts stopped: contracts/models/" in said
    assert "of fct_cdc_nndss_weekly that no other reads, and these don't: mmwr_week (reads mmwr_week)" in said
    assert (view_root / VIEW).read_text(encoding="utf-8") == before


def test_two_view_columns_never_read_one_mart_column(view_root: Path) -> None:
    doc = load_yaml((view_root / VIEW).read_text(encoding="utf-8"))
    columns = doc["schema"][0]["properties"]
    columns.append({**next(p for p in columns if p["name"] == "mmwr_week"), "name": "week_again"})
    (view_root / VIEW).write_text(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True), encoding="utf-8")
    with pytest.raises(ValueError, match=r"these don't: mmwr_week \(reads mmwr_week\)"):
        tg.generate(load_registry(view_root))


@pytest.fixture
def edit_root(tmp_path: Path, path: Path) -> Path:
    """Only the file under test needs to be real. Keep the CLI's registry small and private to each edit."""
    root = write_registry(tmp_path)
    (root / path).parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(REPO / path, root / path)
    return root


def _files(root: Path) -> dict[Path, bytes]:
    return {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}


@pytest.mark.parametrize("path", [product.PRODUCT_FILE, STI])
@pytest.mark.parametrize("marker", [product.PORTS_START, product.PORTS_END])
@pytest.mark.parametrize("altered", ["", "{} "])
def test_a_product_file_without_its_marker_lines_is_refused(
    edit_root: Path, capsys: pytest.CaptureFixture[str], path: Path, marker: str, altered: str
) -> None:
    _edit(edit_root / path, marker + "\n", altered.format(marker) + "\n")
    before = _files(edit_root)
    for args in (["--check"], []):
        assert tg.main([*args, "--root", str(edit_root)]) == 1
        assert f"make contracts stopped: {path}: its generated ports go between" in capsys.readouterr().err
        assert _files(edit_root) == before


@pytest.mark.parametrize("port", [
    "version: 0.0.1\n    contractId: \"sti_us_annual\"",
    "contractId: sti_us_annual\n    version: '0.0.1'  # the view's",
    "version: 0.0.1\n    # the view it serves\n    contractId: sti_us_annual",
])  # fmt: skip
def test_an_output_ports_version_is_written_however_the_port_is_laid_out(root: Path, port: str) -> None:
    views = {c.id: c.version for _p, c in tg.model_contracts(root)}
    _edit(root / STI, f"version: {views['sti_us_annual']}\n    contractId: sti_us_annual", port)
    text = tg.generate(load_registry(root))[STI]
    ports = {p["name"]: p["version"] for p in load_yaml(text)["outputPorts"]}
    assert ports == {name: views[name] for name in ports}
    assert ("# the view" in port) == ("# the view" in text)


@pytest.mark.parametrize(("path", "old", "new", "said"), [
    (STI, "    contractId: sti_us_annual", "    contractId: sti_us_annual\n   x: 1", "not readable YAML"),
    (VIEW, "kind: DataContract", "kind: DataContract\n  x: 1", "not valid YAML"),
    (VIEW, "kind: DataContract", "kind: Contract", "kind must be DataContract"),
])  # fmt: skip
def test_a_hand_editing_mistake_is_said_plainly(
    edit_root: Path, capsys: pytest.CaptureFixture[str], path: Path, old: str, new: str, said: str
) -> None:
    _edit(edit_root / path, old, new)
    before = _files(edit_root)
    for args in (["--check"], []):
        assert tg.main([*args, "--root", str(edit_root)]) == 1
        err = capsys.readouterr().err
        assert err.startswith("make contracts stopped: ") and said in err and path.name.split(".")[0] in err
        assert _files(edit_root) == before


def test_an_output_port_without_a_version_is_refused(root: Path) -> None:
    views = {c.id: c.version for _p, c in tg.model_contracts(root)}
    _edit(
        root / STI, f"    version: {views['sti_us_annual']}\n    contractId: sti_us", "    contractId: sti_us"
    )
    with pytest.raises(ValueError, match="output port sti_us_annual has no version"):
        tg.generate(load_registry(root))


def test_one_run_hashes_the_mart_contract_it_is_about_to_write(root: Path) -> None:
    """code-review on #1087: a source's changed flag label rewrites its mart contract in the same run, and the
    compiled models name the new text, so no second `make contracts` is needed."""
    source = root / "contracts/mdhhs_sti_county.odcs.yaml"
    text = source.read_text(encoding="utf-8")
    assert 'label: "quantity zero"' in text
    source.write_text(text.replace('label: "quantity zero"', 'label: "a quantity of zero"'), encoding="utf-8")
    files = tg.generate(load_registry(root))
    mart = Path("contracts/models/fct_mdhhs_sti_county.odcs.yaml")
    assert "a quantity of zero" in files[mart]
    compiled = yaml.safe_load(files[tg.LIVE_MODELS_FILE])["datasets"]["mdhhs_sti_county"]
    assert compiled["mart_contract_sha256"] == hashlib.sha256(files[mart].encode()).hexdigest()
