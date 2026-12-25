"""A region's code is never read as a state: CDC writes HHS Region 10 as '10', which is also Delaware's FIPS code.

The rows are invented (hard rule 5) under CDC's own column names.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest

from health_data_registry import tools
from tests.fixture_lake_helpers import built, registry

VARIANTS = "cdc_covid_variants"


def _row(region: str, share: str) -> dict[str, str]:
    return {
        "usa_or_hhsregion": region,
        "week_ending": "2026-10-24 00:00:00",
        "variant": "XFG",
        "share": share,
        "share_lo": "0.1",
        "share_hi": "0.9",
        "count_lt10": "0",
        "modeltype": "empiric",
        "time_interval": "4_week",
        "creation_date": "2026-11-20 00:00:00",
    }


def _places(tmp_path: Path, place: str) -> list[str]:
    engine, _ = built(tmp_path, VARIANTS, [_row("10", "0.3"), _row("USA", "0.2")])
    out = tools.get_series(
        engine.registry, engine, condition="XFG", locations=[place], source_id=VARIANTS, fmt="json"
    )
    assert isinstance(out, dict), out
    at = out["columns"].index("location")
    return [r[at] for r in out["rows"]]


def test_delaware_is_never_answered_with_region_10(tmp_path: Path) -> None:
    engine, _ = built(tmp_path, VARIANTS, [_row("10", "0.3")])
    out = str(
        tools.get_series(engine.registry, engine, condition="XFG", locations=["Delaware"], source_id=VARIANTS)
    )
    assert "0.3" not in out


def test_region_10_is_answered_as_region_10(tmp_path: Path) -> None:
    assert _places(tmp_path, "Region 10") == ["Region 10"]


def test_a_renamed_code_is_read_by_its_new_name() -> None:
    col = dataclasses.replace(
        registry().get(VARIANTS).contract.column("region"),
        renamed_labels=(("NE", "Northeast"), ("10", "Region 10"), ("US", "United States")),
    )
    assert (col.place_name("NE"), col.place_name("10"), col.place_name("US")) == (
        "Northeast",
        "Region 10",
        "United States",
    )
    assert col.place_name("Michigan") is None


@pytest.mark.parametrize("number", range(1, 11))
def test_every_hhs_region_number_is_a_region_and_never_a_state(number: int) -> None:
    column = registry().get(VARIANTS).contract.column("region")
    assert column.place_name(str(number)) == f"Region {number}"


def test_a_padded_state_code_is_never_answered_with_a_region(tmp_path: Path) -> None:
    """ "05" is Arkansas's FIPS code; CDC writes Region 5 as "5" only."""
    engine, _ = built(tmp_path, VARIANTS, [_row("5", "0.4")])
    out = str(
        tools.get_series(engine.registry, engine, condition="XFG", locations=["05"], source_id=VARIANTS)
    )
    assert "0.4" not in out
