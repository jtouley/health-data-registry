"""Every ODCS contract validates against the vendored ODCS v3.2.0 JSON schema, and the ODPS data product against
the vendored ODPS v1.1.0 schema, offline.

The validator is the vendored odcs-data-contracts skill's own (.claude/skills/odcs-data-contracts/scripts/
validate_contract.py, Apache-2.0, The Bitol Contributors), which names the root cause of each error. It reads only
the local copies in contracts/schemas/ and never downloads a schema.

Contracts that failed the schema when this test was added are listed once, in KNOWN_INVALID, each with why; the
issue it names tracks fixing them. The list only shrinks: a listed contract that now validates fails this test
until its entry is removed, and any other contract that fails the schema fails at once.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import re
from pathlib import Path
from types import ModuleType

import jsonschema
import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
SCHEMAS = REPO / "contracts" / "schemas"
ODCS_SCHEMA = SCHEMAS / "odcs-json-schema-v3.2.0.json"
ODPS_SCHEMA = SCHEMAS / "odps-json-schema-v1.1.0.json"
VALIDATOR = REPO / ".claude" / "skills" / "odcs-data-contracts" / "scripts" / "validate_contract.py"

_SERVER_TYPE = (
    "servers[].type 'https' is not in ODCS v3.2.0's server type list (an https file host has no type of its own; "
    "'custom' or 'api' fits)"
)
_EQUAL_BOUNDS = (
    "a mustBeBetween with equal bounds fails the schema's uniqueItems; the exact count reads as mustBe"
)
# Contracts that fail the ODCS v3.2.0 schema, each with why. Fixing them changes contract text, so each fix carries
# the version bump `make contract-versions` asks for; that is tracked in the issue named in the PR that added this.
KNOWN_INVALID: dict[str, str] = {
    "contracts/apic_abstracts.odcs.yaml": _SERVER_TYPE,
    "contracts/census_county_pop.odcs.yaml": _SERVER_TYPE,
    "contracts/icid_abstracts.odcs.yaml": _SERVER_TYPE,
    "contracts/idweek_abstracts.odcs.yaml": _SERVER_TYPE,
    "contracts/shea_abstracts.odcs.yaml": _SERVER_TYPE,
    "contracts/detroit_dhd_covid_archive_daily.odcs.yaml": _EQUAL_BOUNDS,
    "contracts/detroit_dhd_resp_ed_weekly.odcs.yaml": _EQUAL_BOUNDS,
    "contracts/mdhhs_measles_county.odcs.yaml": _EQUAL_BOUNDS,
    "contracts/control_plane/owner_decisions.odcs.yaml": (
        "its server declares no path and format, which the schema requires of its server type"
    ),
}


def _validator() -> ModuleType:
    spec = importlib.util.spec_from_file_location("validate_contract", VALIDATOR)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


VC = _validator()
CONTRACTS = sorted(str(p.relative_to(REPO)) for p in (REPO / "contracts").rglob("*.odcs.yaml"))


def _errors(path: str) -> list[tuple[str, str]]:
    schema = json.loads(ODCS_SCHEMA.read_text(encoding="utf-8"))
    validator = jsonschema.validators.validator_for(schema)(schema)
    doc = VC.load_yaml(REPO / path)
    assert doc.get("apiVersion") == "v3.2.0", f"{path}: the vendored schema is ODCS v3.2.0"
    return list(VC.diagnose(doc, validator, VC.key_definitions(schema)))


@pytest.mark.parametrize("path", CONTRACTS)
def test_contract_validates_against_the_vendored_odcs_schema(path: str) -> None:
    errors = _errors(path)
    if path in KNOWN_INVALID:
        assert errors, f"{path} now validates: remove it from KNOWN_INVALID"
    else:
        assert not errors, f"{path} fails the ODCS v3.2.0 schema: " + "; ".join(
            f"{p}: {m}" for p, m in errors
        )


def test_every_known_invalid_contract_exists() -> None:
    assert sorted(set(KNOWN_INVALID) - set(CONTRACTS)) == []


@pytest.mark.parametrize(
    "path", sorted(str(p.relative_to(REPO)) for p in (REPO / "contracts").glob("*.odps.yaml"))
)
def test_data_product_validates_against_the_vendored_odps_schema(path: str) -> None:
    schema = json.loads(ODPS_SCHEMA.read_text(encoding="utf-8"))
    validator = jsonschema.validators.validator_for(schema)(schema)
    doc = yaml.safe_load((REPO / path).read_text(encoding="utf-8"))
    errors = [f"{e.json_path}: {e.message}" for e in validator.iter_errors(doc)]
    assert not errors, f"{path} fails the ODPS v1.1.0 schema: " + "; ".join(errors)


def test_vendored_schemas_match_the_recorded_sha256() -> None:
    readme = (SCHEMAS / "README.md").read_text(encoding="utf-8")
    for schema in (ODCS_SCHEMA, ODPS_SCHEMA):
        digest = hashlib.sha256(schema.read_bytes()).hexdigest()
        assert re.search(rf"`{re.escape(schema.name)}`.*sha256 `{digest}`", readme), (
            f"{schema.name}: its sha256 {digest} is not the one contracts/schemas/README.md records"
        )


def test_validator_reads_only_a_local_schema(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = VALIDATOR.read_text(encoding="utf-8")
    assert "urllib" not in source and "urlopen" not in source
    contract = tmp_path / "x.odcs.yaml"
    contract.write_text("apiVersion: v3.2.0\nkind: DataContract\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ODCS_SCHEMA", raising=False)
    with pytest.raises(SystemExit) as stop:
        VC.main([str(contract)])
    assert stop.value.code == 2
