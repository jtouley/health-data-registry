"""The declarations of #1302's three approved rules, on the real semantic models and synthetic rows (hard rule 5):
which series get no GBD figure, which one declares its own, and the line beside reported cases. No GBD call is made
and no GBD figure is stored (hard rule 7).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import tools
from health_data_registry.query import Engine
from health_data_registry.registry import Series, load_registry
from tests.conftest import SEMANTIC
from tests.toy_lake_helpers import toy_lake

NO_FIGURE = [
    ("ahead_ehe_indicators", "hiv_diagnoses"),
    ("ahead_ehe_jurisdictions", "hiv_diagnoses"),
    ("cdc_atlasplus_hiv_historic", "hiv_diagnoses"),
    ("cdc_hiv_diagnoses_characteristics", "hiv_diagnoses_all"),
    ("cdc_hiv_surveillance_report", "hiv_diagnoses"),
    ("cdc_atlasplus_sti", "late_syphilis_cases"),
    ("cdc_beam_report", "isolates"),
]


@pytest.mark.parametrize(("source", "metric"), NO_FIGURE)
def test_diagnoses_late_stages_and_isolates_have_no_gbd_measure(source: str, metric: str) -> None:
    reg = load_registry()
    by_measure = reg.words.gbd_measure_for_series_measure
    found = [s for s in reg.get(source).semantic.series if s.metric == metric and s.measure == "cases"]
    assert found and all(s.no_gbd_measure and s.gbd_measure(by_measure) is None for s in found)


def test_detroit_latent_syphilis_and_every_isolate_template_have_no_gbd_measure() -> None:
    reg = load_registry()
    (late,) = [
        s
        for s in reg.get("detroit_dhd_epi_annual").semantic.series
        if s.condition == "SyphilisLyear" and s.measure == "cases"
    ]
    assert late.no_gbd_measure
    beam = reg.get("cdc_beam_report").semantic
    assert all(g.no_gbd_measure for g in beam.generic_series)


@pytest.mark.parametrize("source", ["ahead_ehe_indicators", "ahead_ehe_jurisdictions"])
def test_ahead_estimated_new_infections_declare_gbd_incidence_and_the_ages(source: str) -> None:
    reg = load_registry()
    (s,) = [s for s in reg.get(source).semantic.series if s.metric == "hiv_incidence"]
    assert s.gbd_measure(reg.words.gbd_measure_for_series_measure) == "incidence"
    assert s.gbd_counterpart and "13 and over" in s.gbd_counterpart.note


def test_a_series_never_declares_both_a_measure_and_why_none() -> None:
    with pytest.raises(ValueError, match="not both"):
        Series(
            condition="X", label="X", metric="m", measure="estimate", time_dimension="year",
            no_gbd_measure="why", gbd_counterpart={"measure": "incidence", "note": "n"},
        )  # fmt: skip


def _semantic(extra: str) -> str:
    """The toy syphilis count with one more line declared on it."""
    line = "    label: Syphilis\n"
    assert line in SEMANTIC
    return SEMANTIC.replace(line, f"{line}    {extra}\n", 1)


def _ask(tmp_path: Path, extra: str = "") -> tuple[str, Any]:
    reg, eng = toy_lake(tmp_path, semantic=_semantic(extra) if extra else SEMANTIC)
    series: Any = tools.get_series(reg, eng, condition="syphilis", locations=["Michigan"])
    aligned: Any = tools.get_aligned_with_gbd(
        reg, eng, condition="syphilis", locations=["Michigan"], fmt="json"
    )
    return series, aligned


def _figures(text: str) -> list[str]:
    """The observed rows of a get_series answer, without the columns that differ from run to run."""
    return [line.split(",")[2] for line in text.splitlines() if line.startswith("Michigan,")]


def test_a_series_with_no_gbd_figure_is_offered_no_call(tmp_path: Path) -> None:
    series, aligned = _ask(tmp_path / "declared", 'no_gbd_measure: "counts diagnoses."')
    plain, _ = _ask(tmp_path / "plain")
    assert _figures(series) == _figures(plain) != []  # a declaration changes no observed figure
    assert "gbd_context" not in aligned
    assert any("counts diagnoses." in n for n in aligned["notes"])
    assert tools.REPORTED_CASES_SAID not in aligned["notes"]


def test_a_declared_counterpart_is_offered_with_its_difference(tmp_path: Path) -> None:
    """A declared counterpart is paired: the row carries the call, and its note says how the two differ."""
    _, aligned = _ask(tmp_path, 'gbd_counterpart: {measure: deaths, note: "Ages differ."}')
    at = aligned["columns"].index
    (row,) = [r for r in aligned["rows"] if r[-1]]
    assert "measure='deaths'" in row[-1] and row[at("gbd_relationship_note")].endswith("Ages differ.")
    assert "don't pair" not in row[at("gbd_relationship_note")]
    assert sum(n.endswith("Ages differ.") for n in aligned["notes"]) == 1


def test_the_difference_is_said_where_the_call_is_offered_with_no_rows(tmp_path: Path) -> None:
    reg, eng = toy_lake(
        tmp_path, semantic=_semantic('gbd_counterpart: {measure: deaths, note: "Ages differ."}')
    )
    out: Any = tools.get_aligned_with_gbd(reg, eng, condition="syphilis", locations=["Alaska"], fmt="json")
    (line,) = out["gbd_context"]
    assert "counterpart of" in line and "Ages differ." in line and "Background only" not in line
    assert any(n.endswith("Ages differ.") for n in out["notes"])
    assert tools.REPORTED_CASES_SAID not in out["notes"]  # no reported-case row is shown


def test_reported_cases_are_said_once_to_differ_from_a_modelled_figure(tmp_path: Path) -> None:
    """Rule 3, and a series that fits no rule: it keeps its background call, never as a counterpart."""
    _, aligned = _ask(tmp_path)
    assert aligned["notes"].count(tools.REPORTED_CASES_SAID) == 1
    assert all(r[-1] == "" for r in aligned["rows"]) and aligned["gbd_context"]


# A diagnosis, a late or unknown-duration stage or an isolate count, by the words its own declarations use.
NOT_A_NEW_INFECTION = re.compile(
    r"(?i)unknown duration|late syphilis|syphilislyear|hiv diagnos|immunodeficiency virus diagnos|diagnoses|"
    r"isolates from people|living with"
)


def _covered() -> list[tuple[str, Series]]:
    """Every named series and bound template of a diagnosis, late stage, isolate count or prevalence."""
    found = []
    for ds in load_registry():
        bound = [s for label in ds.entry.conditions.labels for s in ds.condition_series(label)]
        for s in [*ds.semantic.series, *bound]:
            if s.measure in ("cases", "rate") and NOT_A_NEW_INFECTION.search(f"{s.condition} {s.label}"):
                found.append((ds.id, s))
    return found


def test_no_series_or_template_of_a_diagnosis_late_stage_or_isolate_count_has_a_gbd_measure() -> None:
    by_measure = load_registry().words.gbd_measure_for_series_measure
    found = _covered()
    assert len(found) > 20
    assert not [(source, s.label) for source, s in found if s.gbd_measure(by_measure)]


def test_no_route_offers_a_call_for_a_diagnosis_late_stage_isolate_or_prevalence_series() -> None:
    """The rows route ends at gbd_measure (above); here, the no-rows fallback and the study plan, series by series."""
    reg = load_registry()
    for source, condition in sorted({(source, s.condition) for source, s in _covered()}):
        ds = reg.get(source)
        for s in tools._label_series(ds, condition):
            if s.measure not in ("cases", "rate") or "death" in s.label.lower():
                continue
            background: dict[str, Any] = {}
            tools._uncovered_gbd(reg, condition, [(ds, s)], [], ["Michigan"], (None, None), set(), background)
            assert not background, (source, s.label)
            assert tools._gbd_for_plan(reg, ds, s, ["Michigan"], (None, None)) == ([], []), (source, s.label)


@pytest.mark.parametrize(
    "condition",
    [
        "Unknown duration or late syphilis",
        "late syphilis",
        "Syphilis, Unknown duration or late",
        "HIV prevalence",
    ],
)
def test_no_wording_of_the_question_gets_a_gbd_call(tmp_path: Path, condition: str) -> None:
    reg = load_registry()
    eng = Engine(registry=reg, lake=tmp_path)  # nothing loaded: the no-rows route
    out: Any = tools.get_aligned_with_gbd(reg, eng, condition=condition, locations=["Michigan"], fmt="json")
    assert "gbd_context" not in out
    plan: Any = tools.suggest_datasets(reg, f"plan a study of {condition} in Michigan", fmt="json")
    assert "incidence" not in str(plan.get("gbd_context", [])) + str(plan.get("outside_registry", []))


@pytest.mark.parametrize("source", ["ahead_ehe_indicators", "ahead_ehe_jurisdictions"])
def test_ahead_estimates_are_paired_the_same_way_with_and_without_rows(source: str) -> None:
    reg = load_registry()
    ds = reg.get(source)
    (s,) = [s for s in ds.semantic.series if s.metric == "hiv_incidence"]
    (xw,) = [x for x in ds.entry.gbd.causes if x.condition == s.condition]
    assert tools._scope_for(reg, ds, s, xw) == "same"
    background: dict[str, Any] = {}
    tools._uncovered_gbd(reg, "HIV", [(ds, s)], [], ["Michigan"], (None, None), set(), background)
    (line,) = [k.said() for k in background.values()]
    assert "counterpart of" in line and "13 and over" in line and "Background only" not in line


def test_the_study_plan_says_how_ahead_and_gbd_differ_in_age() -> None:
    reg = load_registry()
    ds = reg.get("ahead_ehe_indicators")
    (s,) = [s for s in ds.semantic.series if s.metric == "hiv_incidence"]
    (step,), background = tools._gbd_for_plan(reg, ds, s, ["Michigan"], (None, None))
    assert not background
    assert "13 and over" in step.why
