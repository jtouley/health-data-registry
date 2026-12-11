"""The data products' ports (ADR 0020, proposed in PR #397) against the sources they read: each port's declared rows are the
labels its contract says they are, read from the source's own catalog entry."""

from __future__ import annotations

import re
from pathlib import Path

from health_data_registry import transform_gen as tg
from health_data_registry.registry import Contract, load_registry

REPO = Path(__file__).resolve().parent.parent


def _cases(contract: Contract, column: str) -> list[tuple[str, str]]:
    prop = next(p for p in tg._mart_properties(contract) if p["name"] == column)
    spec = tg._custom_props(prop)[tg.DERIVED_BY]
    return [(c["when"]["matches"], c["then"]) for c in spec["cases"]]


def test_the_vpd_port_keeps_each_catalogued_vaccine_preventable_label_and_names_its_disease() -> None:
    reg = load_registry(REPO)
    port = {c.id: c for _p, c in tg.model_contracts(REPO)}["vpd_nndss_weekly"]
    rows = tg.rows_where(port)
    assert rows is not None
    pattern = str(rows["matches"])
    labels = list(reg.get("cdc_nndss_weekly").entry.conditions.labels)
    kept = [label for label in labels if re.fullmatch(pattern, label)]
    diseases = {
        label: next(name for rx, name in _cases(port, "disease") if re.fullmatch(rx, label)) for label in kept
    }
    assert set(diseases.values()) == {
        "Haemophilus influenzae, invasive disease", "Invasive pneumococcal disease", "Measles",
        "Meningococcal disease", "Mumps", "Pertussis", "Polio", "Rubella", "Congenital rubella syndrome",
        "Tetanus", "Varicella"}  # fmt: skip
    assert diseases["Rubella, congenital syndrome"] == "Congenital rubella syndrome"
    assert diseases["Rubella"] == "Rubella"
    # Nothing else: no hepatitis, influenza or other condition is in this port.
    assert not [label for label in kept if re.match(r"(Hepatitis|Influenza|Novel|Legionellosis)", label)]
    assert (
        len(kept) == 25
    )  # Hib 5, IPD 4, meningococcal 5, measles, polio, rubella, varicella 2 each, 4 single
