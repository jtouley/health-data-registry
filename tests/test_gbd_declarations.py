"""The declarations of #1302's three approved rules, on the real semantic models and synthetic rows (hard rule 5):
which series get no GBD figure, which one declares its own, and the line beside reported cases. No GBD call is made
and no GBD figure is stored (hard rule 7).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from health_data_registry import tools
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


def test_a_series_with_no_gbd_figure_is_offered_no_call(tmp_path: Path) -> None:
    series, aligned = _ask(tmp_path, 'no_gbd_measure: "counts diagnoses."')
    assert "get_multi_location_trend" not in series
    assert "gbd_context" not in aligned
    assert any("counts diagnoses." in n for n in aligned["notes"])
    assert tools.REPORTED_CASES_SAID not in aligned["notes"]


def test_a_declared_counterpart_is_offered_with_its_difference(tmp_path: Path) -> None:
    _, aligned = _ask(tmp_path, 'gbd_counterpart: {measure: deaths, note: "Ages differ."}')
    (line,) = aligned["gbd_context"]
    assert "measure='deaths'" in line
    assert any(n.endswith("Ages differ.") for n in aligned["notes"])


def test_reported_cases_are_said_once_to_differ_from_a_modelled_figure(tmp_path: Path) -> None:
    """Rule 3, and a series that fits no rule: it keeps its background call, never as a counterpart."""
    series, aligned = _ask(tmp_path)
    assert "get_multi_location_trend" not in series
    assert aligned["notes"].count(tools.REPORTED_CASES_SAID) == 1
    assert all(r[-1] == "" for r in aligned["rows"]) and aligned["gbd_context"]
