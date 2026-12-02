"""cdc_tb_reporting_areas: CDC's footnote markers on place names ('United States1', 'New York State2') still match
the places asked for, through the contract's renamedLabels, and New York State keeps its partial-place note."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, cast

from health_data_registry import tools
from health_data_registry.registry import load_registry

PRINTED = ["United States1", "", "Michigan", "New York State2", "New York City", "Guam"]


class Labels:
    """The one engine call place matching makes: the distinct labels the table prints."""

    def __init__(self, labels: Sequence[str]) -> None:
        self.labels = list(labels)

    def distinct_values(self, _dataset: str, _column: str) -> list[Any]:
        return self.labels


def _match(locations: Sequence[str]) -> tuple[dict[Any, str], list[str]]:
    ds = load_registry().get("cdc_tb_reporting_areas")
    series = ds.semantic.series[0]
    return tools._match_places(cast(Any, Labels(PRINTED)), ds, series, locations)


def test_a_footnote_marker_after_the_name_still_matches_the_place() -> None:
    got, unmatched = _match(["United States", "New York", "Michigan"])
    assert got == {"United States1": "United States", "New York State2": "New York", "Michigan": "Michigan"}
    assert unmatched == []


def test_an_area_geo_does_not_know_matches_by_its_printed_name() -> None:
    got, unmatched = _match(["New York City", "Guam", "Atlantis"])
    assert got == {"New York City": "New York City", "Guam": "Guam"}
    assert unmatched == ["Atlantis"]


def test_new_york_state_is_declared_a_part_of_new_york() -> None:
    col = load_registry().get("cdc_tb_reporting_areas").contract.column("reporting_area")
    assert dict(col.partial_places) == {
        "New York State2": "New York State without New York City, which reports on its own (CDC's table footnote "
        "2); not the whole state of New York"
    }
