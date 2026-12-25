"""A state asked of a source that gives figures by HHS region is told which region to ask for, never given its figure.

The rows are invented (hard rule 5) under CDC's own column names.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from health_data_registry import analysis, geo, tools
from health_data_registry.query import Engine
from tests.fixture_lake_helpers import built, registry

VARIANTS = "cdc_covid_variants"


def _engine(tmp_path: Path) -> Engine:
    rows: list[dict[str, Any]] = [
        {
            "usa_or_hhsregion": region,
            "week_ending": "2026-10-24 00:00:00",
            "variant": variant,
            "share": "0.3125",
            "share_lo": "0.1",
            "share_hi": "0.9",
            "count_lt10": "0",
            "modeltype": "empiric",
            "time_interval": "4_week",
            "creation_date": "2026-11-20 00:00:00",
        }
        for region in ("3", "5", "9", "USA")
        for variant in ("XFG", "KP.3.1.1")
    ]
    return built(tmp_path, VARIANTS, rows)[0]


@pytest.mark.parametrize(
    ("asked", "said"),
    [
        (
            "Michigan",
            "Michigan is in HHS Region 5, with Illinois, Indiana, Minnesota, Ohio and Wisconsin. What to ask next: "
            '"XFG in Region 5"',
        ),
        ("DE", "Delaware is in HHS Region 3, with District of Columbia, Maryland, Pennsylvania"),
        ("Washington DC", "District of Columbia is in HHS Region 3"),
        ("Guam", "Guam is in HHS Region 9"),
    ],
)
def test_a_state_is_told_its_region_and_never_given_the_regions_figure(
    tmp_path: Path, asked: str, said: str
) -> None:
    engine = _engine(tmp_path)
    out = str(
        tools.get_series(engine.registry, engine, condition="XFG", locations=[asked], source_id=VARIANTS)
    )
    assert said in out, out
    assert "0.3125" not in out


@pytest.mark.parametrize("variant", ["XFG", "XFG variant", "xfg", "KP.3.1.1"])
def test_a_variant_name_alone_is_read_as_the_variant(tmp_path: Path, variant: str) -> None:
    engine = _engine(tmp_path)
    out = str(tools.get_series(engine.registry, engine, condition=variant, locations=["Delaware"]))
    assert "Delaware is in HHS Region 3" in out, out
    assert "No loaded source reports" not in out
    national = str(tools.get_series(engine.registry, engine, condition=variant, locations=["United States"]))
    assert "0.3125" in national, national


@pytest.mark.parametrize("words", ["Other", "NA", "XFG deaths"])
def test_words_that_are_not_a_variant_name_alone_stay_closed(tmp_path: Path, words: str) -> None:
    engine = _engine(tmp_path)
    out = str(tools.get_series(engine.registry, engine, condition=words, locations=["United States"]))
    assert "0.3125" not in out, out


def test_the_analysis_tools_say_it_too(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    out = str(
        analysis.get_rate(
            engine.registry, engine, condition="XFG", year=2026, locations=["Michigan"], source_id=VARIANTS
        )
    )
    assert "Michigan is in HHS Region 5" in out, out
    assert "0.3125" not in out


def test_it_is_said_beside_the_places_that_did_answer(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    out = str(
        tools.get_series(
            engine.registry,
            engine,
            condition="XFG",
            locations=["Michigan", "United States"],
            source_id=VARIANTS,
        )
    )
    assert "Michigan is in HHS Region 5" in out, out


def test_a_census_region_source_is_unaffected(tmp_path: Path) -> None:
    """CDC's AR & HAI regions are Census divisions, so they declare no region scheme."""
    engine = built(tmp_path, "cdc_nhsn_ar_hai")[0]
    ds = registry().get("cdc_nhsn_ar_hai")
    assert "region" in ds.entry.geography
    assert all(tools.region_note(engine, ds, s, "Michigan") == [] for s in ds.semantic.series)


def test_every_state_dc_and_territory_is_in_exactly_one_region() -> None:
    named = [p.name for p in geo.places() if p.level == "state"] + [name for _, name in geo.TERRITORIES]
    found = {name: geo.hhs_region(name) for name in named}
    assert all(found.values()), found
    listed = [m.name for n, m in found.items() if m is not None]
    assert sorted(listed) == sorted(named)
    assert {m.region for m in found.values() if m is not None} == set(range(1, 11))


@pytest.mark.parametrize("words", ["10", "05", "United States", "Travis County, Texas", "New York City"])
def test_nothing_else_is_read_as_a_state(words: str) -> None:
    assert geo.hhs_region(words) is None


def test_only_sources_with_region_places_declare_a_scheme() -> None:
    declared = [d for d in registry().datasets.values() if d.entry.region_scheme]
    assert declared
    assert all("region" in d.entry.geography for d in declared)
