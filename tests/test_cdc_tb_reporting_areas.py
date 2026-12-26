"""cdc_tb_reporting_areas: CDC's footnote markers on place names ('United States1', 'New York State2') still match
the places asked for, through the contract's renamedLabels, and New York State keeps its partial-place note. Read
end to end from the synthetic load, CDC's blank spacer rows name no place, so a request for every place works."""

from __future__ import annotations

import dataclasses
import json
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any, cast

import pytest

from health_data_registry import tools
from health_data_registry.query import Engine
from health_data_registry.registry import Column, Dataset, Registry, load_registry
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import raw_fetch

DS = "cdc_tb_reporting_areas"
FIXTURE = (
    Path(__file__).parent
    / "fixtures/transform/raw_records/cdc_tb_reporting_areas/20260108T000000Z-000000000041.ndjson"
)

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


def _column(renamed: dict[str, str]) -> Column:
    col = load_registry().get(DS).contract.column("reporting_area")
    return dataclasses.replace(col, renamed_labels=tuple(renamed.items()), partial_places=())


def test_only_a_footnote_marker_rename_makes_a_label_a_place() -> None:
    # A drafted rename of a sub-area to its state must not serve the sub-area as the whole state.
    col = _column(
        {"Chicago": "Illinois", "Kings County*": "New York", "Texas\u2020": "Texas", "Ohio12": "Ohio"}
    )
    assert tools._place_of(col, "Chicago") is None
    assert tools._place_of(col, "Kings County*") is None
    assert tools._place_of(col, "Texas\u2020") is not None
    assert tools._place_of(col, "Ohio12") is not None
    assert tools._place_of(col, "Michigan") is not None


@pytest.fixture
def loaded(tmp_path: Path) -> tuple[Registry, Engine, Dataset]:
    """The synthetic load (the dbt fixture's raw records) built into a lake the way a refresh builds it."""
    reg = load_registry()
    ds = reg.get(DS)
    records = [json.loads(line) for line in FIXTURE.read_text().splitlines() if line.strip()]
    lake = tmp_path / "lake"
    lake.mkdir()
    f = tmp_path / "r.ndjson"
    write_ndjson(f, records)
    build_snapshot(lake, ds, [raw_fetch(ds.entry.source.api_url, records)], [f])
    return reg, Engine(registry=reg, lake=lake), ds


def test_every_place_asked_for_returns_the_table_without_the_spacer_rows(
    loaded: tuple[Registry, Engine, Dataset],
) -> None:
    _reg, eng, ds = loaded
    assert "" not in eng.distinct_values(DS, "reporting_area")
    rows, unmatched, _sql = tools.series_rows(eng, ds, ds.semantic.series[0], [], None, None)
    assert unmatched == []
    assert {r.place for r in rows} == {"United States", "Toy State", "New York", "New York City", "Guam"}
    assert len(rows) == 10


def test_new_york_state_is_served_with_its_partial_note_and_never_keyed_to_new_york(
    loaded: tuple[Registry, Engine, Dataset],
) -> None:
    reg, eng, _ds = loaded
    series = tools.get_series(
        reg, eng, condition="Tuberculosis", locations=["New York"], source_id=DS, fmt="json"
    )
    assert isinstance(series, dict) and series["rows"]
    assert {r[0] for r in series["rows"]} == {"New York"}
    assert any("'New York' here is New York State without New York City" in n for n in series["notes"])
    aligned = tools.get_aligned_with_gbd(
        reg, eng, condition="Tuberculosis", locations=["New York"], fmt="json"
    )
    assert isinstance(aligned, dict)
    cols = aligned["columns"]
    ours = [dict(zip(cols, r, strict=True)) for r in aligned["rows"] if r[cols.index("source_id")] == DS]
    assert ours and all(r["gbd_location_name"] == "" and r["fips"] == "" for r in ours)
    assert any("New York State without New York City" in n and "not keyed to a GBD location" in n
               for n in aligned["notes"])  # fmt: skip


def test_footnote_1s_areas_are_declared_once_and_the_rule_lists_the_same() -> None:
    """The mart reads the declaration; a quality rule's SQL can't, so it is held to it here (#592)."""
    contract = load_registry().get(DS).contract
    declared = {c["property"]: c["value"] for c in contract.raw["customProperties"]}
    areas = declared["areasOutsideUsTotal"]
    (table,) = contract.raw["schema"]
    footnote = next(c["value"] for c in table["customProperties"] if c["property"] == "footnoteKey")
    assert len(areas) == 8 and all(a in footnote.split(" 2 ")[0] for a in areas)
    (rule,) = [
        q for p in table["properties"] for q in p.get("quality") or [] if q.get("id") == "us_total_reconciles"
    ]
    listed = rule["query"].split("NOT IN (", 1)[1].split(")", 1)[0]
    assert re.findall(r"'([^']*)'", listed) == areas
