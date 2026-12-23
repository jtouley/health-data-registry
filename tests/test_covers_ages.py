"""A coverage series says which ages it is of, so a question naming another age group still gets the figure
with a plain note (hard rule 2, #204). Declarations live in the semantic models and _question_words.yaml.
"""

from __future__ import annotations

from pathlib import Path

from health_data_registry import tools
from health_data_registry.registry import load_registry

ROOT = Path(__file__).resolve().parents[1]
TEEN = "cdc_nis_teen_coverage"
CHILD = "cdc_nis_child_coverage"
ADULT = "cdc_adult_vax_coverage"


def test_coverage_models_declare_the_ages_they_cover() -> None:
    reg = load_registry(ROOT)
    assert reg.get(TEEN).semantic.covers_ages is not None
    assert reg.get(TEEN).semantic.covers_ages.groups == ["teen"]
    assert reg.get(CHILD).semantic.covers_ages is not None
    assert "childhood" in reg.get(CHILD).semantic.covers_ages.groups
    assert "teen" not in (reg.get(CHILD).semantic.covers_ages.groups)
    flu = reg.get("cdc_fluvaxview_coverage")
    by_label = {s.label: s.covers_ages for s in flu.semantic.series}
    children = next(c for label, c in by_label.items() if "children 6 months-17 years" in label)
    adults = next(c for label, c in by_label.items() if "adults 18 years" in label)
    assert children is not None and set(children.groups) == {"childhood", "teen"}
    assert adults is not None and adults.groups == ["adult"]


def test_a_bare_vaccination_question_still_names_no_vaccine() -> None:
    reg = load_registry(ROOT)
    assert tools.series_for(reg, "vaccination") == []
    assert tools.series_for(reg, "childhood vaccination") == []
    assert tools.series_for(reg, "childhood vaccination coverage") == []
    assert TEEN not in {ds.id for ds, _s in tools.series_for(reg, "vaccination")}


def test_childhood_tdap_vaccination_still_finds_the_tdap_series() -> None:
    """Age words used to keep the question from naming the series, so it returned nothing."""
    found = {
        (ds.id, s.condition) for ds, s in tools.series_for(load_registry(ROOT), "childhood Tdap vaccination")
    }
    assert (TEEN, "Tdap vaccination") in found
    assert (ADULT, "Tdap vaccination") in found


def test_teen_tdap_vaccination_finds_the_teen_series() -> None:
    found = {ds.id for ds, _s in tools.series_for(load_registry(ROOT), "teen Tdap vaccination")}
    assert TEEN in found


def test_age_mismatch_notes_name_the_ages_the_figure_covers() -> None:
    reg = load_registry(ROOT)
    matches = tools.series_for(reg, "childhood Tdap vaccination")
    notes = tools.age_mismatch_notes(reg, "childhood Tdap vaccination", matches)
    assert notes
    teen = [n for n in notes if "teens 13-17" in n]
    assert teen and all("childhood" in n and "still shown" in n for n in teen)
    child_matches = tools.series_for(reg, "children MMR vaccination")
    child_notes = tools.age_mismatch_notes(reg, "children MMR vaccination", child_matches)
    assert any(ds.id == CHILD for ds, _s in child_matches)
    assert not any("children 0-35 months" in n and CHILD in n for n in child_notes)


def test_suggest_datasets_says_when_a_source_covers_other_ages() -> None:
    out = tools.suggest_datasets(load_registry(ROOT), "childhood vaccination in Michigan", fmt="json")
    assert isinstance(out, dict)
    rows = [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]
    by_id = {r["source_id"]: r for r in rows}
    assert CHILD in by_id
    teen = by_id[TEEN]
    assert "teens 13-17" in teen["why"]
    assert "childhood" in teen["why"]
    assert teen["can_answer"] != "no"
    child = by_id[CHILD]
    assert child["can_answer"] != "no"
    assert "doesn't cover this condition" not in child["why"]
