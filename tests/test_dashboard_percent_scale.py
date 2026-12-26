"""Each dashboard's percent figures are declared on the scale its page shows them: a share of 1 (0.82 shown as
82%) or a percent from 0 to 100. Values are kept as published; a share is said as a percent in answers."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from health_data_registry.registry import load_registry
from health_data_registry.tools import in_percent

ROOT = Path(__file__).resolve().parents[1]
SHARES = (
    "detroit_dhd_covid_hospital",
    "detroit_dhd_covid_vax_age",
    "detroit_dhd_covid_vax_michigan",
    "detroit_dhd_covid_vax_places",
    "mdhhs_hiv_causes_of_death",
)
PERCENTS = (
    "detroit_dhd_covid_vax_sex",
    "detroit_dhd_measles_vaccination",
    "detroit_dhd_resp_ed_demographics",
    "detroit_dhd_resp_ed_weekly",
    "detroit_dhd_resp_immunization",
    "mdhhs_resp_ed_overall",
    "mdhhs_resp_imm_covid_state_coverage",
    "mdhhs_resp_imm_flu_state_coverage",
    "mdhhs_resp_imm_rsv_infant",
    "mdhhs_resp_imm_rsv_older",
    "mdhhs_resp_imm_state_age",
    "mdhhs_resp_imm_summary",
    "mdhhs_resp_imm_summary_places",
)


def _fixture_figures(source_id: str, field: str) -> list[float]:
    files = (ROOT / "tests" / "fixtures" / "transform" / "raw_records" / source_id).glob("*.ndjson")
    values = [json.loads(line).get(field) for f in files for line in f.read_text().splitlines()]
    return [float(v) for v in values if v not in (None, "")]


@pytest.mark.parametrize("source_id", SHARES + PERCENTS)
def test_percent_figures_are_declared_on_the_scale_the_page_shows(source_id: str) -> None:
    ds = load_registry(ROOT).get(source_id)
    measures = [m for m in ds.semantic.measures if m.kind == "percent"]
    assert measures
    for measure in measures:
        figures = _fixture_figures(source_id, ds.contract.column(measure.column).source_field)
        if source_id in SHARES:
            assert measure.unit.startswith("proportion (0 to 1)")
            assert all(v <= 1 for v in figures)
            assert in_percent(measure.unit, 0.25) == "= 25%"
        else:
            assert measure.unit.startswith("percent (0 to 100)")
            assert not figures or max(figures) > 1
            assert in_percent(measure.unit, 25.0) == ""


def test_detroits_measles_vaccination_is_described_as_the_percent_it_is() -> None:
    """The dashboard's data carry 0 to 100. The caveat and the meaning said "a fraction", which invites a reader to
    multiply by 100; the unit already said percent."""
    ds = load_registry(ROOT).get("detroit_dhd_measles_vaccination")
    said = [*ds.entry.caveats, json.dumps(ds.contract.raw)]
    assert not [text for text in said if "fraction" in text.casefold()]


def test_every_percent_of_detroits_vaccination_by_place_is_a_share_of_one() -> None:
    ds = load_registry(ROOT).get("detroit_dhd_covid_vax_places")
    units = {c.name: c.unit for c in ds.contract.columns if c.name.endswith("_percent")}
    assert len(units) == 4 and {str(u).split(" as published")[0] for u in units.values()} == {
        "proportion (0 to 1)"
    }
