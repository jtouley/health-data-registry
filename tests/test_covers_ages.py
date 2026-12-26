"""A coverage series says which ages it is of, so a question naming another age group still gets the figure
with a plain note (hard rule 2, #204). Declarations live in the semantic models and _question_words.yaml.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from health_data_registry import tools
from health_data_registry.query import Engine
from health_data_registry.registry import RegistryError, _check_vaccination_coverage, load_registry
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import raw_fetch

ROOT = Path(__file__).resolve().parents[1]
TEEN = "cdc_nis_teen_coverage"
CHILD = "cdc_nis_child_coverage"
ADULT = "cdc_adult_vax_coverage"
FLU = "cdc_fluvaxview_coverage"
KINDERGARTEN = "cdc_schoolvaxview_kindergarten"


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


def _found(condition: str) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for ds, s in tools.series_for(load_registry(ROOT), condition):
        out.setdefault(ds.id, set()).add(s.condition)
    return out


def test_a_vaccination_question_that_names_no_vaccine_gets_every_coverage_series() -> None:
    """It used to say that no source reports it, though CDC's childhood vaccination survey is loaded."""
    every = _found("vaccination")
    assert {CHILD, TEEN, ADULT} <= set(every)
    assert set(_found("vaccines")) == set(every)
    assert {"MMR vaccination", "DTaP vaccination", "Polio vaccination"} <= every[CHILD]


@pytest.mark.parametrize("source", ["cdc_covid_adult_coverage", "cdc_rsv_adult_coverage"])
def test_adult_only_coverage_answers_vaccination_in_general_and_never_a_childhood_question(
    source: str,
) -> None:
    """A word that could be of anything ("coverage", "uptake") still names no vaccine (#256)."""
    assert len(_found("vaccination")[source]) == 1
    for asked in ("childhood vaccination coverage", "coverage", "up to date", "uptake"):
        assert source not in _found(asked), asked


def test_a_childhood_vaccination_question_gets_childrens_coverage_and_no_other_ages() -> None:
    for asked in ("childhood vaccination", "childhood vaccination coverage", "child vaccines"):
        found = _found(asked)
        assert CHILD in found and TEEN not in found and ADULT not in found, asked
    assert CHILD not in _found("teen vaccination") and TEEN in _found("teen vaccination")
    flu = [s.label for d, s in tools.series_for(load_registry(ROOT), "childhood vaccination") if d.id == FLU]
    assert flu and all("children" in label for label in flu)  # never the figure for everyone


EXEMPTIONS = [
    "Kindergartners with any exemption",
    "Kindergartners with a medical exemption",
    "Kindergartners with a non-medical exemption",
]


@pytest.mark.parametrize("asked", ["vaccination", "kindergarten vaccination"])
def test_a_vaccination_question_gets_coverage_and_never_an_exemption_percentage(asked: str) -> None:
    found = tools.series_for(load_registry(ROOT), asked, source_id=KINDERGARTEN)
    assert found and {s.metric for _, s in found} == {"kindergarten_coverage"}


@pytest.mark.parametrize(
    "asked",
    ["exemption", "kindergarten exemption", "vaccination exemption", "kindergarten vaccine exemption"],
)
def test_an_exemption_question_still_gets_the_exemptions(asked: str) -> None:
    found = tools.series_for(load_registry(ROOT), asked, source_id=KINDERGARTEN)
    assert [s.label for _, s in found] == EXEMPTIONS


def test_vaccination_coverage_names_a_metric_of_the_model() -> None:
    model = load_registry(ROOT).get(KINDERGARTEN).semantic
    with pytest.raises(RegistryError, match="vaccination_coverage names 'nothing'"):
        _check_vaccination_coverage(
            KINDERGARTEN, model.model_copy(update={"vaccination_coverage": ["nothing"]})
        )


def test_other_ages_are_said_in_the_reason_and_never_make_the_verdict_unknown() -> None:
    reg = load_registry(ROOT)
    verdicts = []
    for asked in ("kindergarten vaccination coverage", "adult vaccination coverage"):
        out = tools.suggest_datasets(reg, asked, fmt="json")
        assert isinstance(out, dict)
        rows = {r["source_id"]: r for r in (dict(zip(out["columns"], x, strict=True)) for x in out["rows"])}
        verdicts.append(rows[KINDERGARTEN]["can_answer"])
        assert ("covers kindergartners; the question asked about" in rows[KINDERGARTEN]["why"]) is (
            asked.startswith("adult")
        )
    assert verdicts[0] == verdicts[1]


@pytest.mark.parametrize(
    ("asked", "first"),
    [
        (
            "What share of kindergartners got MMR in each state in 2019, and how many had exemptions?",
            KINDERGARTEN,
        ),
        ("How many toddlers got MMR in 2019?", CHILD),
        ("toddler MMR vaccination coverage in Ohio", CHILD),
        ("teen HPV vaccination in Michigan", TEEN),
        ("adult Tdap vaccination coverage", ADULT),
    ],
)
def test_among_sources_that_match_as_well_the_one_of_the_ages_asked_comes_first(
    asked: str, first: str
) -> None:
    """The word "vaccination" read into "kindergartners got MMR" is no match of the question's own words."""
    out = tools.suggest_datasets(load_registry(ROOT), asked, fmt="json")
    assert isinstance(out, dict)
    assert out["rows"][0][out["columns"].index("source_id")] == first


def test_a_sources_own_label_still_names_its_own_series() -> None:
    """ "Kindergarten MMR coverage" names an age and a vaccine, and already asks for coverage: nothing is added."""
    found = tools.series_for(load_registry(ROOT), "Kindergarten MMR coverage", source_id=KINDERGARTEN)
    assert [s.label for _, s in found] == ["Kindergarten MMR coverage"]


def test_childhood_mmr_reaches_the_childhood_survey() -> None:
    assert _found("childhood MMR")[CHILD] == {"MMR vaccination"}
    # A name a disease shares still means the disease: no coverage figure is given for it unasked.
    assert CHILD not in _found("childhood influenza") and CHILD not in _found("childhood measles")
    assert tools.gated_hints(load_registry(ROOT), "vaccination") == []


@pytest.mark.parametrize("asked", ["childhood vaccination", "childhood MMR", "vaccination"])
def test_suggest_datasets_offers_the_childhood_survey(asked: str) -> None:
    out = tools.suggest_datasets(load_registry(ROOT), asked, fmt="json")
    assert isinstance(out, dict)
    rows = {r["source_id"]: r for r in (dict(zip(out["columns"], x, strict=True)) for x in out["rows"])}
    assert rows[CHILD]["can_answer"] != "no", rows[CHILD]["why"]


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


@pytest.mark.parametrize(
    ("asked", "included"),
    [
        ("vaccination", False),
        ("adult vaccination", False),
        ("Influenza vaccination", False),
        ("influenza vaccination coverage", False),
        ("influenza vaccination in pregnancy", True),
        ("vaccination pregnancy", True),
    ],
)
def test_figures_for_pregnancy_come_only_when_pregnancy_is_said(asked: str, included: bool) -> None:
    found = {ds.id for ds, _s in tools.series_for(load_registry(ROOT), asked)}
    assert ("cdc_vsd_pregnancy_flu_vax" in found) is included


def test_naming_the_pregnancy_source_is_enough() -> None:
    found = tools.series_for(
        load_registry(ROOT), "Influenza vaccination", source_id="cdc_vsd_pregnancy_flu_vax"
    )
    assert [ds.id for ds, _s in found] == ["cdc_vsd_pregnancy_flu_vax"]


def test_influenza_in_pregnancy_asks_about_illness_not_vaccination() -> None:
    assert "cdc_vsd_pregnancy_flu_vax" not in {
        d.id for d, _ in tools.series_for(load_registry(ROOT), "influenza in pregnancy")
    }


@pytest.mark.parametrize("asked", ["flu vaccination in pregnancy", "flu vaccine pregnancy"])
def test_flu_wording_reaches_the_pregnancy_figures(asked: str) -> None:
    assert "cdc_vsd_pregnancy_flu_vax" in {d.id for d, _ in tools.series_for(load_registry(ROOT), asked)}


def test_get_series_says_when_a_figure_covers_other_ages_than_asked(tmp_path: Path) -> None:
    reg = load_registry(Path(__file__).resolve().parents[1])
    record = {
        "vaccine": "Pneumococcal", "dose": "", "geography_type": "States/Local Areas", "geography": "Michigan",
        "fips": "26", "year_season": "2022", "dimension_type": ">=65 Years", "dimension": "Overall",
        "coverage_estimate": "68.0",
    }  # fmt: skip
    lake = tmp_path / "lake"
    lake.mkdir()
    f = tmp_path / "p.ndjson"
    write_ndjson(f, [record])
    ds = reg.get("cdc_adult_vax_coverage")
    build_snapshot(lake, ds, [raw_fetch("https://data.cdc.gov/resource/x.json", [record])], [f])
    out = tools.get_series(
        reg, Engine(registry=reg, lake=lake), condition="childhood pneumococcal vaccination", source_id=ds.id,
        fmt="json",
    )  # fmt: skip
    assert isinstance(out, dict), out
    assert any("The question asked about childhood" in n for n in out["notes"]), out["notes"]
