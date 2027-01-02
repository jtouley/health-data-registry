"""A city written with its state ("Detroit, Michigan") is read wherever the city alone is."""

from __future__ import annotations

from pathlib import Path

import pytest

from health_data_registry import coverage, geo, private, tools
from health_data_registry.query import Engine
from tests.adapters.helpers import fetch_of
from tests.fixture_lake_helpers import fixture_records, registry

# Every (source, city) whose declared coverage names that city itself.
CITY_SOURCES = [
    (ds.id, city.name)
    for ds in registry()
    for city in geo._load().cities
    if city.key in (coverage.declared_coverage(ds).place_keys or ())
]


def test_the_city_sources_are_found() -> None:
    assert {"detroit_dhd_measles_vaccination", "detroit_dhd_hiv_annual"} <= {s for s, _ in CITY_SOURCES}


@pytest.mark.parametrize(("source", "city"), CITY_SOURCES)
def test_a_city_with_its_state_is_read_like_the_city_alone(source: str, city: str) -> None:
    ds = registry().get(source)
    key = geo.key_for(city)
    assert key is not None
    state = geo.name_of(key[:5])
    place = geo.place(state or "")
    assert place is not None
    for asked in (city, f"{city}, {place.name}", f"{city}, {place.postal}"):
        assert tools.not_read_live(ds, [asked]) is None, asked


def test_a_city_written_with_another_state_is_not_that_city() -> None:
    ds = registry().get("detroit_dhd_measles_vaccination")
    assert tools.not_read_live(ds, ["Detroit, Ohio"]) is not None


def test_a_city_only_source_answers_the_city_with_its_state(tmp_path: Path) -> None:
    ds = registry().get("detroit_dhd_resp_immunization")
    records = [
        {k: v for k, v in r.items() if not k.startswith("hdr_")} for r in fixture_records(ds.id)
    ]  # the store adds the read dates itself
    private.write_history(tmp_path, ds, records, [fetch_of("https://example.invalid/made-up", b"made up")])
    engine = Engine(registry=registry(), lake=tmp_path, hub=None, fetch_at_run_time=False)
    condition = ds.semantic.series[0].label
    answers = [
        tools.get_series(engine.registry, engine, condition=condition, locations=[asked], fmt="json")
        for asked in ("Detroit", "Detroit, Michigan", "Detroit, MI")
    ]
    rows = [a["rows"] for a in answers if isinstance(a, dict)]
    assert len(rows) == 3 and rows[0] and rows[0] == rows[1] == rows[2]
