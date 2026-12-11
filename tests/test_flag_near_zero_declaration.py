"""The near-zero review queue's thresholds agree with their declaration.

contracts/models/flag_near_zero_running_totals.odcs.yaml records the thresholds as the lead's declaration, pending
maintainer review (customProperty ``declaration``). The model reads them from the dbt variables in
transform/dbt_project.yml, so a variable edited apart from the contract would change the queue while the contract
still declared the old values. This test ties the two together.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

REPO = Path(__file__).resolve().parents[1]
CONTRACT = REPO / "contracts" / "models" / "flag_near_zero_running_totals.odcs.yaml"


def _custom(doc: dict[str, Any], name: str) -> Any:
    return next(p["value"] for p in doc["customProperties"] if p["property"] == name)


def test_dbt_vars_equal_the_declared_thresholds() -> None:
    contract = yaml.safe_load(CONTRACT.read_text())
    declarations = _custom(contract, "declaration")
    assert len(declarations) == 1
    declared = declarations[0]["values"]
    project = yaml.safe_load((REPO / "transform" / "dbt_project.yml").read_text())
    dbt_vars = project["vars"]
    assert declared == {"near_zero_ytd_max": 1, "near_zero_prior_year_min": 10}
    for name, value in declared.items():
        assert dbt_vars[name] == value, (
            f"{name}: dbt_project.yml has {dbt_vars[name]!r}, the contract declares {value!r}"
        )


def test_the_declaration_stays_pending_and_its_question_open() -> None:
    contract = yaml.safe_load(CONTRACT.read_text())
    assert _custom(contract, "declaration")[0]["status"] == "pending maintainer review"
    assert any("thresholds" in q for q in _custom(contract, "openQuestions"))
