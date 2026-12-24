"""validate's check of every contract against Bitol's official ODCS schema (odcs_schema.py, #301).

The real contracts are checked by `validate` itself, which CI's Checks job runs, so nothing here repeats it."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml
from jsonschema import Draft201909Validator

from health_data_registry import cli, odcs_schema
from tests.conftest import CONTRACT, write_registry

SERVER = {"server": "site", "type": "custom", "location": "https://example.org/data"}
ROWS = {"id": "row_count", "type": "library", "metric": "rowCount", "dimension": "completeness",
        "severity": "warn", "description": "Six rows.", "mustBe": 6}  # fmt: skip


def contract(**changes: Any) -> dict[str, Any]:
    doc: dict[str, Any] = yaml.safe_load(CONTRACT)
    doc["servers"] = [SERVER]
    doc["schema"][0]["quality"] = [ROWS]
    return {**doc, **changes}


def saved(root: Path, doc: dict[str, Any], name: str = "toy_cases.odcs.yaml") -> Path:
    path = root / "contracts" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    return root


def broken(how: str) -> dict[str, Any]:
    doc = contract()
    if how == "server type":
        doc["servers"] = [{**SERVER, "type": "https"}]
    elif how == "dataset key":
        doc["dataset"] = "toy_cases"
    elif how == "between equal ends":
        rule = {k: v for k, v in ROWS.items() if k != "mustBe"}
        doc["schema"][0]["quality"] = [{**rule, "mustBeBetween": [6, 6]}]
    elif how == "local server":
        doc["servers"] = [{"server": "repository", "type": "local", "location": "a/b.ndjson"}]
    return doc


def test_a_contract_that_follows_the_standard_passes(tmp_path: Path) -> None:
    assert odcs_schema.check_contracts(saved(tmp_path, contract())) == ([], [], 1)


@pytest.mark.parametrize(
    ("how", "place"),
    [("server type", "servers/0/type"), ("dataset key", "top level"),
     ("between equal ends", "schema/0/quality/0"), ("local server", "servers/0")],
)  # fmt: skip
def test_a_contract_broken_in_each_way_we_had_fails(how: str, place: str, tmp_path: Path) -> None:
    problems, _, _ = odcs_schema.check_contracts(saved(tmp_path, broken(how)))
    assert any(p.startswith(f"contracts/toy_cases.odcs.yaml: {place}: ") for p in problems)
    assert not any("Unevaluated" in p for p in problems)  # names keys that are fine


def test_an_unknown_key_with_nothing_else_wrong_is_still_named(tmp_path: Path) -> None:
    doc = contract()
    doc["schema"][0]["properties"][0]["nickname"] = "area"
    problems, _, _ = odcs_schema.check_contracts(saved(tmp_path, doc))
    assert len(problems) == 1 and "schema/0/properties/0" in problems[0] and "'nickname'" in problems[0]


@pytest.mark.parametrize("how", ["server type", "dataset key", "between equal ends", "local server"])
def test_validate_fails_on_each_of_them(
    how: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = write_registry(tmp_path / "reg")
    monkeypatch.setenv("HDR_REGISTRY", str(root))
    monkeypatch.setenv("HDR_LAKE", str(tmp_path / "lake"))
    saved(root, contract())
    assert cli.main(["validate"]) == 0
    assert "ok   ODCS schema v3.2.0: 1 contracts checked" in capsys.readouterr().out
    saved(root, broken(how))
    assert cli.main(["validate"]) != 0
    # Our own rule parser refuses equal ends first, when the registry loads.
    said = "use mustBe" if how == "between equal ends" else "FAIL ODCS schema: contracts/toy_cases.odcs.yaml"
    assert said in capsys.readouterr().err


def test_an_older_api_version_is_named(tmp_path: Path) -> None:
    problems, _, _ = odcs_schema.check_contracts(saved(tmp_path, contract(apiVersion="v3.1.0")))
    assert problems == [
        "contracts/toy_cases.odcs.yaml: apiVersion: must be v3.2.0, the version this check reads"
    ]


def test_remembering_valid_parts_changes_no_result() -> None:
    schema = odcs_schema.load_schema()
    checker, plain = odcs_schema.validator(schema), Draft201909Validator(schema)
    docs = [
        contract(),
        *(broken(h) for h in ("server type", "dataset key", "between equal ends")),
        contract(),
    ]
    for doc in json.loads(json.dumps(docs)):
        got, want = (sorted((list(map(str, e.absolute_path)), e.message) for e in v.iter_errors(doc))
                     for v in (checker, plain))  # fmt: skip
        assert got == want


def test_a_known_exception_covers_only_its_own_fault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    name = "contracts/toy_cases.odcs.yaml"
    known = odcs_schema.KnownException("#1", frozenset({"servers/0"}))
    monkeypatch.setattr(odcs_schema, "KNOWN_EXCEPTIONS", {name: known})
    problems, excepted, _ = odcs_schema.check_contracts(saved(tmp_path, broken("local server")))
    assert problems == [] and excepted == [f"{name} doesn't fit the ODCS schema at servers/0 (#1)"]
    also = {**broken("local server"), "dataset": "toy_cases"}
    problems, excepted, _ = odcs_schema.check_contracts(saved(tmp_path, also))
    assert problems and all("'dataset' was unexpected" in p for p in problems) and excepted == []
    problems, _, _ = odcs_schema.check_contracts(saved(tmp_path, contract()))
    assert problems == [f"{name}: now fits the ODCS schema; remove it from odcs_schema.KNOWN_EXCEPTIONS"]


def test_a_changed_or_missing_schema_is_refused(tmp_path: Path) -> None:
    changed = tmp_path / "schema.json"
    changed.write_bytes(odcs_schema.SCHEMA.read_bytes() + b"\n")
    for path in (changed, tmp_path / "none.json"):
        with pytest.raises(odcs_schema.SchemaUnusable, match="missing or has changed"):
            odcs_schema.load_schema(path)


def test_the_server_never_loads_the_schema_check() -> None:
    code = "import sys, health_data_registry.server; print('health_data_registry.odcs_schema' in sys.modules)"
    ran = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)  # noqa: S603
    assert ran.stdout.strip() == "False"
