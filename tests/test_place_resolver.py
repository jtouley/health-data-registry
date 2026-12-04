"""geo as a thin resolver from a clinician's words to dim_place keys, read only from dim_place's contract.

The go-live baselines of 4 Dec: WHO countries by former name (Swaziland), WHO regions by name (Africa), the world,
HHS regions and their states, the territories (Guam, the U.S. Virgin Islands), 'Georgia' as a state and a country,
and a misspelt place read only when it is close to exactly one name.
"""

from __future__ import annotations

import pytest

from health_data_registry import geo


@pytest.mark.parametrize(
    ("words", "keys"),
    [
        ("Swaziland", ("SWZ",)),
        ("Eswatini", ("SWZ",)),
        ("South Africa", ("ZAF",)),
        ("Bolivia", ("BOL",)),  # ISO's 'Bolivia, Plurinational State of', by its short name
        ("Africa", ("WHO-AFR",)),
        ("AFR", ("WHO-AFR",)),
        ("Region of the Americas", ("WHO-AMR",)),
        ("world", ("WHO-GLOBAL",)),
        ("HHS Region 5", ("HHS-5",)),
        (
            "Region 5",
            (),
        ),  # only a source that declares its regions are HHS regions reads a bare 'Region 5' so
        ("GU", ("US-66",)),
        ("US Virgin Islands", ("US-78",)),
        ("United States", ("USA",)),
        ("Georgia", ("US-13", "GEO")),
        ("Georgia (country)", ("GEO",)),
        ("Georgia (US state)", ("US-13",)),
        ("Korea", ()),  # a short name two countries share names neither
    ],
)
def test_resolve_reads_every_declared_name(words: str, keys: tuple[str, ...]) -> None:
    assert geo.resolve(words) == keys


def test_a_territory_and_its_own_iso_code_are_one_place() -> None:
    assert set(geo.resolve("Guam")) == {"US-66", "GUM"}
    assert geo.ambiguous("Guam") == [] and geo.iso3_of("US-66") == "GUM" and geo.iso3_of("USA") == "USA"


def test_georgia_asks_which_one_is_meant() -> None:
    meanings = geo.ambiguous("Georgia")
    assert len(meanings) == 2 and "'GA'" in meanings[0] and "'GEO'" in meanings[1]
    assert geo.ambiguous("GA") == [] and geo.ambiguous("Georgia (country)") == []


def test_regions_and_their_members() -> None:
    assert geo.members("HHS-5") == ("US-17", "US-18", "US-26", "US-27", "US-39", "US-55")
    assert geo.region_of("US-26", "hhs_region") == "HHS-5"
    assert geo.region_of("USA", "who_region") == "WHO-AMR"
    assert geo.region_of("SWZ", "who_region") == "WHO-AFR"
    assert geo.world() == "WHO-GLOBAL"
    assert [geo.level_of(k) for k in ("WHO-GLOBAL", "WHO-AFR", "HHS-10", "US-66")] == [
        "global",
        "who_region",
        "hhs_region",
        "state",
    ]
    assert all(geo.is_place_key(k) for k in ("WHO-GLOBAL", "HHS-1", "HHS-10", "US-78"))


def test_the_territories_can_be_named_in_a_question() -> None:
    named, _ = geo.places_named("measles cases in Guam and the US Virgin Islands")
    assert ("Guam", "US-66") in named and ("United States Virgin Islands", "US-78") in named


@pytest.mark.parametrize(
    ("words", "key"),
    [
        ("Michgan", "US-26"),
        ("Calfornia", "US-06"),
        ("South Afrca", "ZAF"),
        ("Swazilnd", "SWZ"),
        ("Nigera", None),  # Nigeria or Niger
        ("Lagos", None),  # a short name needs a closer match: never Laos
        ("Ohio", None),  # known as written
        ("Wayne County, Michigan", None),  # a place written inside a state is known
    ],
)
def test_a_misspelling_is_read_only_when_close_to_one_place(words: str, key: str | None) -> None:
    assert geo.misspelt(words) == key
