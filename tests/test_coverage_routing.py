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


def _reg() -> Registry:
    return load_registry(ROOT)


def test_the_coverage_sources_are_all_here() -> None:
    assert {d.id for d in _reg()} >= COVERAGE


@pytest.mark.parametrize("disease", DISEASES)
def test_get_series_for_a_disease_serves_no_coverage(disease: str) -> None:
    assert not [(d.id, s.label) for d, s in tools.series_for(_reg(), disease) if d.id in COVERAGE]


@pytest.mark.parametrize("disease", DISEASES)
def test_suggest_datasets_for_a_disease_never_leads_with_coverage(disease: str) -> None:
    reg = _reg()
    out = tools.suggest_datasets(reg, f"{disease} in Michigan in 2023", fmt="json")
    assert isinstance(out, dict)
    role = out["columns"].index("role")
    leading = {r[0] for r in out["rows"] if r[role] in ("direct", "unknown")}
    assert not leading & COVERAGE, (disease, leading & COVERAGE)
    names = {tools._plain_name(reg.get(sid)) for sid in COVERAGE}
    lead = next((n for n in out["notes"] if "get_series" in n), "")
    assert not any(n in lead for n in names), lead


@pytest.mark.parametrize("disease", ["polio", "varicella", "hepatitis B", "influenza"])
def test_a_vaccination_question_still_gets_coverage(disease: str) -> None:
    hits = {d.id for d, _ in tools.series_for(_reg(), f"{disease} vaccination coverage")}
    assert hits & COVERAGE, disease


def test_a_source_holding_the_disease_is_never_ruled_out_by_a_gated_label() -> None:
    # NNDSS names hepatitis B in an ungated label; a gated coverage label elsewhere never rules NNDSS out.
    out = tools.suggest_datasets(_reg(), "hepatitis B in Michigan in 2023", fmt="json")
    assert isinstance(out, dict)
    role = out["columns"].index("role")
    assert "cdc_nndss_weekly" in {r[0] for r in out["rows"] if r[role] == "direct"}


def test_the_gate_reads_only_the_labels_the_source_s_hits_name() -> None:
    reg = _reg()
    ds = reg.get("cdc_nis_child_coverage")
    words = tools._gated_labels(reg, ds, {"hepatitis", "b"}, {"hepatitis", "b", "michigan"})
    assert words and "vaccination" in words  # Hep B, gated; never "Hep A" by the bare word "hepatitis"


def test_a_plain_polio_question_leads_with_poliomyelitis_and_serves_no_coverage() -> None:
    # "polio" is an abbreviation in routing_vocabulary.yaml, so suggest_datasets points to NNDSS's Poliomyelitis
    # labels without leading with coverage; get_series("polio") serves no coverage either.
    reg = _reg()
    out = tools.suggest_datasets(reg, "polio in Michigan in 2023", fmt="json")
    assert isinstance(out, dict)
    lead = next(n for n in out["notes"] if "get_series" in n)
    assert "Poliomyelitis" in lead, out["notes"]
    found = {(d.id, s.condition) for d, s in tools.series_for(reg, "polio")}
    assert not {d for d, _ in found} & COVERAGE


@pytest.mark.parametrize(
    ("question", "lead"),
    [
        ("polio vaccination coverage in Ohio", "CDC Vaccination Coverage among Young Children may have"),
        (
            "polio vaccination coverage in Michigan",
            "Michigan Department of Health and Human Services Immunization report cards",
        ),
        (
            "influenza vaccination coverage in Michigan",
            "Michigan Department of Health and Human Services Michigan Influenza immunization coverage",
        ),
    ],
)
def test_a_vaccination_question_leads_with_the_coverage_it_asks_about(question: str, lead: str) -> None:
    # A question in a coverage source's gate words is led by that source; a source of the condition's own case
    # counts is named with why it isn't the answer, and its gap isn't stacked on the lead (#1021). MDHHS's
    # report cards declare Michigan and lead there; Michigan
    # influenza coverage declares Michigan, so that state source leads; CDC FluVaxView stays offered.
    out = tools.suggest_datasets(_reg(), question, fmt="json")
    assert isinstance(out, dict)
    rows = [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]
    named = {r["source_id"]: r for r in rows}
    assert out["notes"][1].startswith(lead), out["notes"]
    if "influenza" in question:
        assert named["cdc_fluvaxview_coverage"]["can_answer"] != "no", named["cdc_fluvaxview_coverage"]
    assert not any(tools.NOT_ASKED in n for n in out["notes"]), out["notes"]
    nndss = named.get("cdc_nndss_weekly")
    if nndss is not None:
        assert nndss["role"] != "direct", nndss


def test_a_plain_disease_question_still_leads_with_its_case_counts() -> None:
    out = tools.suggest_datasets(_reg(), "polio in Michigan in 2023", fmt="json")
    assert isinstance(out, dict)
    assert not any(tools.NOT_ASKED in n for n in out["notes"]), out["notes"]


@pytest.mark.parametrize(
    ("question", "expected_sources"),
    [
        ("hepatitis A vaccination coverage in Michigan", {"cdc_nis_child_coverage", "cdc_nis_teen_coverage"}),
        (
            "hepatitis B vaccination coverage in Michigan",
            {"cdc_nis_child_coverage", "cdc_nis_teen_coverage", "cdc_schoolvaxview_kindergarten"},
        ),
        (
            "measles vaccination coverage in Michigan",
            {"cdc_nis_child_coverage", "cdc_nis_teen_coverage", "cdc_schoolvaxview_kindergarten"},
        ),
        (
            "pertussis vaccination coverage in Michigan",
            {
                "cdc_nis_child_coverage",
                "cdc_nis_teen_coverage",
                "cdc_schoolvaxview_kindergarten",
                "cdc_adult_vax_coverage",
            },
        ),
    ],
)
def test_vaccination_questions_do_not_rule_out_sources_holding_that_vaccine(
    question: str, expected_sources: set[str]
) -> None:
    out = tools.suggest_datasets(_reg(), question, fmt="json")
    assert isinstance(out, dict)
    rows = {r[0]: dict(zip(out["columns"], r, strict=True)) for r in out["rows"]}
    for sid in expected_sources:
        row = rows.get(sid)
        assert row is not None, (question, sid)
        assert row["role"] != "none", (question, sid, row)
        assert "doesn't cover this condition" not in str(row.get("why", "")), (question, sid, row)
