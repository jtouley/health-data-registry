"""Shared by tests/test_publish.py and the tests that import from it (moved out of that test module as-is)."""

from __future__ import annotations

from pathlib import Path

from health_data_registry.registry import Registry
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import CATALOG, CONTRACT, RECORDS, SEMANTIC, pass_toy_build, raw_fetch

RUN = "2026-11-24"


LISTED_TERMS = "https://www.who.int/about/policies/publishing/data-policy/terms-and-conditions"


ODPS = """\
apiVersion: v1.1.0
kind: DataProduct
id: toy-hub
name: Toy hub
version: 0.1.0
outputPorts:
  - {name: toy_cases, type: tables, version: 0.1.0, contractId: toy_cases,
     customProperties: [{property: hosted, value: true}]}
  - {name: toy_listed, type: tables, version: 0.1.0, contractId: toy_listed,
     customProperties: [{property: hosted, value: false}]}
"""


def write_hub_registry(root: Path, *, areas: str = "[respiratory, stis]", licence_text: bool = True) -> Path:
    for d in ("catalog", "contracts", "semantic", "licenses"):
        (root / d).mkdir(parents=True, exist_ok=True)
    cat = CATALOG.replace(
        "research_areas: [infectious_disease]\n", f"research_areas: [infectious_disease]\nid_areas: {areas}\n"
    )
    (root / "catalog" / "toy_cases.yaml").write_text(cat)
    (root / "contracts" / "toy_cases.odcs.yaml").write_text(CONTRACT)
    (root / "semantic" / "toy_cases.yaml").write_text(SEMANTIC)
    listed = cat.replace("toy_cases", "toy_listed").replace(
        "licence: {id: public-domain-us-federal, redistribution: true, "
        'terms_url: "https://www.cdc.gov/other/agencymaterials.html"}',
        f'licence: {{id: CC-BY-NC-SA-3.0-IGO, name: "CC BY-NC-SA 3.0 IGO", redistribution: false, '
        f'terms_url: "{LISTED_TERMS}"}}',
    )
    listed = listed.replace("hosting: public\n", "")
    assert "redistribution: false" in listed and "hosting:" not in listed
    (root / "catalog" / "toy_listed.yaml").write_text(listed)
    (root / "contracts" / "toy_listed.odcs.yaml").write_text(CONTRACT.replace("toy_cases", "toy_listed"))
    (root / "semantic" / "toy_listed.yaml").write_text(SEMANTIC.replace("toy_cases", "toy_listed"))
    (root / "contracts" / "health-data-registry.odps.yaml").write_text(ODPS)
    if licence_text:
        (root / "licenses" / "public-domain-us-federal.md").write_text(
            "US federal works are public domain.\n"
        )
    return root


def make_lake(lake: Path, registry: Registry, tmp: Path, *, partial: bool = False) -> Path:
    lake.mkdir(parents=True, exist_ok=True)
    f = tmp / "page.ndjson"
    write_ndjson(f, RECORDS)
    build_snapshot(
        lake,
        registry.get("toy_cases"),
        [raw_fetch("https://data.cdc.gov/resource/toy0-toy0.json", RECORDS)],
        [f],
        partial=partial,
    )
    if not partial:  # a hub upload carries the build that passed the gate on this lake
        pass_toy_build(registry, lake)
    return lake
