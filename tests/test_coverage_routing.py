"""A disease's name gets the disease's figures, not vaccination coverage (#192).

Seven coverage sources name their series after the vaccine (CDC's own labels: 'Polio', 'Influenza', 'Hep B'), so a
plain question about the disease used to match them. Every coverage series answers only a question that asks about
vaccination (asked_with), in get_series and in suggest_datasets alike; a question that does ask still gets them.
Every row is still served (ADR 0018): this is about which series answer which question. On the real catalog,
contracts and semantic models (no rows are read).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from health_data_registry import tools
from health_data_registry.registry import Registry, load_registry

ROOT = Path(__file__).resolve().parents[1]

COVERAGE = {
    "cdc_adult_vax_coverage",
    "cdc_covid_adult_coverage",
    "cdc_fluvaxview_coverage",
    "cdc_nis_child_coverage",
    "cdc_nis_teen_coverage",
    "cdc_rsv_adult_coverage",
    "cdc_schoolvaxview_kindergarten",
}
# The diseases the coverage sources' vaccine labels name, as a clinician asks about them.
DISEASES = [
    "pneumococcal disease",
    "tetanus",
    "shingles",
    "COVID-19",
    "influenza",
    "hepatitis A",
    "hepatitis B",
    "Haemophilus influenzae",
    "polio",
    "rotavirus",
    "varicella",
    "HPV",
    "RSV",
    "meningococcal disease",
]


@pytest.fixture(scope="module")
def reg() -> Registry:
    return load_registry(ROOT)


def test_the_coverage_sources_are_all_here(reg: Registry) -> None:
    assert {d.id for d in reg} >= COVERAGE


@pytest.mark.parametrize("disease", DISEASES)
def test_get_series_for_a_disease_serves_no_coverage(reg: Registry, disease: str) -> None:
    assert not [(d.id, s.label) for d, s in tools.series_for(reg, disease) if d.id in COVERAGE]


@pytest.mark.parametrize("disease", DISEASES)
def test_suggest_datasets_for_a_disease_never_leads_with_coverage(reg: Registry, disease: str) -> None:
    out = tools.suggest_datasets(reg, f"{disease} in Michigan in 2023", fmt="json")
    assert isinstance(out, dict)
    role = out["columns"].index("role")
    leading = {r[0] for r in out["rows"] if r[role] in ("direct", "unknown")}
    assert not leading & COVERAGE, (disease, leading & COVERAGE)
    names = {tools._plain_name(reg.get(sid)) for sid in COVERAGE}
    lead = next((n for n in out["notes"] if "get_series" in n), "")
    assert not any(n in lead for n in names), lead


@pytest.mark.parametrize("disease", ["polio", "varicella", "hepatitis B", "influenza"])
def test_a_vaccination_question_still_gets_coverage(reg: Registry, disease: str) -> None:
    hits = {d.id for d, _ in tools.series_for(reg, f"{disease} vaccination coverage")}
    assert hits & COVERAGE, disease


def test_a_source_holding_the_disease_is_never_ruled_out_by_a_gated_label(reg: Registry) -> None:
    # NNDSS names hepatitis B in an ungated label; a gated coverage label elsewhere never rules NNDSS out.
    out = tools.suggest_datasets(reg, "hepatitis B in Michigan in 2023", fmt="json")
    assert isinstance(out, dict)
    role = out["columns"].index("role")
    assert "cdc_nndss_weekly" in {r[0] for r in out["rows"] if r[role] == "direct"}


def test_the_gate_reads_only_the_labels_the_source_s_hits_name(reg: Registry) -> None:
    ds = reg.get("cdc_nis_child_coverage")
    words = tools._gated_labels(reg, ds, {"hepatitis", "b"}, {"hepatitis", "b", "michigan"})
    assert words and "vaccination" in words  # Hep B, gated; never "Hep A" by the bare word "hepatitis"
