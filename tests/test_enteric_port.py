"""The enteric and foodborne product's first port against the NNDSS catalog: its declared rows are exactly the labels
its contract names, read from the source's own catalog entry, each with its disease."""

from __future__ import annotations

import re
from pathlib import Path

from health_data_registry import transform_gen as tg
from health_data_registry.registry import load_registry

REPO = Path(__file__).resolve().parent.parent


def test_the_enteric_port_keeps_each_catalogued_enteric_label_and_names_its_disease() -> None:
    reg = load_registry(REPO)
    port = {c.id: c for _p, c in tg.model_contracts(REPO)}["enteric_nndss_weekly"]
    rows = tg.rows_where(port)
    assert rows is not None
    pattern = str(rows["matches"])
    labels = list(reg.get("cdc_nndss_weekly").entry.conditions.labels)
    kept = [label for label in labels if re.fullmatch(pattern, label)]
    prop = next(p for p in tg._mart_properties(port) if p["name"] == "disease")
    cases = tg._custom_props(prop)[tg.DERIVED_BY]["cases"]
    diseases = {
        label: next(c["then"] for c in cases if re.fullmatch(c["when"]["matches"], label)) for label in kept
    }
    # Every case of the disease column matches at least one catalogued label, so none is a typo.
    assert {c["then"] for c in cases} == set(diseases.values())
    assert diseases["SalmonellaParatyphi infection"] == diseases["Salmonella Paratyphi infection"]
    assert not [label for label in kept if re.match(r"(Hepatitis|Legionellosis|Botulism, Infant)", label)]
    # Each case status is named, so a label CDC adds later (such as a 'Total') stays out until a maintainer adds it.
    assert not [
        p
        for p in ("Listeriosis, Total", "Cronobacter invasive infection, infants, Total")
        if re.fullmatch(pattern, p)
    ]
    assert len(kept) == 20  # listeriosis, vibriosis, Cronobacter and Paratyphi two labels each, 12 single
