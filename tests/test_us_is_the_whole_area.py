"""A source whose one figure is the United States' own answers a question that names the United States.

Live 0.1.6 declined ("one figure for the publisher's whole area, not by place, so nothing is shown for the United
States") and offered another source's figures: the series declared no place_is, though its area is the nation.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from health_data_registry import tools
from health_data_registry.registry import load_registry

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = load_registry(ROOT)

# Every series with no place column in a source whose only geography is the nation. The two HAICViz sources are left
# out: their figures are pooled surveillance sites, not the United States.
NATIONAL = [
    (ds.id, s)
    for ds in REGISTRY.datasets.values()
    if list(ds.entry.geography) == ["nation"] and ds.id not in {"cdc_haicviz_isa", "cdc_haicviz_mugsi"}
    for s in ds.semantic.series
    if s.location_dimension is None
]


def test_there_are_national_series_to_check() -> None:
    assert {d for d, _ in NATIONAL} >= {"cdc_sti_annual", "cdc_tb_age_group", "cdc_nhanes_id_prevalence"}


@pytest.mark.parametrize("asked", ["United States", "US"])
def test_the_united_states_is_answered_by_the_series_own_figure(asked: str) -> None:
    declined = sorted({ds_id for ds_id, s in NATIONAL if tools.not_by_place(s, [asked])})
    assert declined == []


def test_a_state_is_still_not_answered_by_a_national_figure() -> None:
    answered = sorted({ds_id for ds_id, s in NATIONAL if not tools.not_by_place(s, ["Michigan"])})
    assert answered == []
