"""How a place a physician names is matched to each source's own place labels, from declarations only.

Each test is a question from the MCP test reports of 2 Dec 2026 (scratchpad mcp-test-*.md), asked of a synthetic
source shaped like the one that failed:
- resp F1 / hepvax 3: "United States" of a source whose one figure is national (NREVSS, NCHS, HepTracker Total);
- resp F2: "United States" of a source whose national row is labelled 'Overall' (RESP-NET);
- hepvax 9: "nothing is shown for Michigan" printed under Michigan rows;
- resp F8, hai F8: Guam, a territory, and a source that counts it only in its national figure (NHSN);
- dev 4, live 1: a country by name ("Brazil") where the source writes ISO3 codes (WHO);
- dev 6, live 5: Detroit, a city, of a city source and of a state source.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from health_data_registry import geo, tools, transform_gen
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, RegistryError, load_registry
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import CATALOG, CONTRACT, SEMANTIC, raw_fetch, write_registry

NATIONAL_NOTE = "all toy sites combined: the network's catchment counties, not every state"
PLACE_COLUMN = (
    "customProperties: [{property: role, value: dimension}, {property: sourceField, value: states}]"
)
# A RESP-NET-like source: its national row is labelled 'Overall', declared in the contract (nationalLabels).
OVERALL_CONTRACT = CONTRACT.replace(
    PLACE_COLUMN,
    "customProperties:\n"
    "          - {property: role, value: dimension}\n"
    "          - {property: sourceField, value: states}\n"
    f'          - {{property: nationalLabels, value: {{"Overall": "{NATIONAL_NOTE}"}}}}',
)
# A HepTracker-like national series (one figure, declared covers_place), a pooled one (no place declared), a
# Detroit-only one, and an NHSN-like declaration that Guam is counted only in the 'Overall' row.
SEMANTIC_PLUS = SEMANTIC.replace(
    "  - {name: state, column: reporting_area, type: categorical, non_additive: false, description: Reporting area}",
    "  - name: state\n"
    "    column: reporting_area\n"
    "    type: categorical\n"
    "    non_additive: false\n"
    "    description: Reporting area\n"
    "    counted_within: {Guam: Overall}\n"
    '    counted_within_reason: "the toy publisher shows small territories only in its national figure"',
) + (
    """\
  - condition: syphilis
    label: Syphilis, nationwide
    metric: case_count
    measure: cases
    filters: {condition: Syphilis, state: Overall}
    place_coverage: the toy publisher's nationwide row
    covers_place: United States
    time_dimension: year
  - condition: syphilis
    label: Syphilis (pooled sites)
    metric: case_count
    measure: cases
    filters: {condition: Syphilis}
    place_coverage: the toy sites combined, not by state
    time_dimension: year
  - condition: measles
    label: Measles (city of Detroit)
    metric: case_count
    measure: cases
    filters: {condition: Measles}
    place_coverage: City of Detroit (as the toy department reports it)
    covers_place: Detroit
    time_dimension: year
"""
)
RECORDS = [
    {"states": "MICHIGAN", "year": "2023", "label": "Legionellosis", "m1": "310", "m2": "3.1"},
    {"states": "OHIO", "year": "2023", "label": "Legionellosis", "m1": "400", "m2": "3.4"},
    {"states": "Overall", "year": "2023", "label": "Legionellosis", "m1": "9000", "m2": "2.7"},
    {"states": "MICHIGAN", "year": "2023", "label": "Syphilis", "m1": "1000", "m2": "10.0"},
    {"states": "Overall", "year": "2023", "label": "Syphilis", "m1": "50000", "m2": "15.0"},
    {"states": "MICHIGAN", "year": "2023", "label": "Measles", "m1": "4", "m2": "0.1"},
]


def _engine(
    tmp_path: Path, contract: str, semantic: str, records: list[dict[str, str]]
) -> tuple[Registry, Engine]:
    reg = load_registry(
        write_registry(tmp_path / "reg", contract=contract, semantic=semantic, catalog=CATALOG)
    )
    lake = tmp_path / "lake"
    lake.mkdir()
    f = tmp_path / "p.ndjson"
    write_ndjson(f, records)
    build_snapshot(
        lake, reg.get("toy_cases"), [raw_fetch("https://data.cdc.gov/resource/t.json", records)], [f]
    )
    return reg, Engine(registry=reg, lake=lake)


@pytest.fixture
def setup(tmp_path: Path) -> tuple[Registry, Engine]:
    return _engine(tmp_path, OVERALL_CONTRACT, SEMANTIC_PLUS, RECORDS)


def _json(out: Any) -> dict[str, Any]:
    assert isinstance(out, dict)
    return out


def _rows(out: dict[str, Any]) -> list[dict[str, Any]]:
    return [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]


# ------------------------------------------------------------------------- the place reference list


def test_places_come_from_the_reference_contract() -> None:
    assert geo.nation() == "United States"
    assert geo.place("Guam") == geo.place("GU") == geo.place("66")
    guam = geo.place("Guam")
    assert guam is not None and guam.level == "territory"  # its own place, never part of the nation
    assert geo.place_name("Virgin Islands") == "United States Virgin Islands"
    pr = geo.place("Puerto Rico")
    assert pr is not None and pr.level == "territory"
    brazil = geo.country("Brazil")
    assert brazil is not None and brazil == geo.country("BRA") == geo.country("bra")
    bolivia = geo.country("Bolivia")
    assert bolivia is not None and bolivia.iso3 == "BOL"
    assert geo.country("Korea") is None  # a short name two countries share names neither
    assert geo.country("United States") is None and geo.place_name("USA") == "United States"
    assert geo.place_name("City of Detroit") == geo.place_name("Detroit") == "Detroit"
    assert geo.containing_state("Detroit") == geo.place("Michigan")
    assert geo.containing_state("Hagatna, Guam") == guam
    assert geo.containing_state("Travis County") is None  # a bare county is never guessed into a state


def test_reference_contract_is_a_valid_contract() -> None:
    import yaml

    from health_data_registry.registry import parse_contract

    path = Path(__file__).resolve().parents[1] / geo.REFERENCE
    contract = parse_contract(yaml.safe_load(path.read_text(encoding="utf-8")), expected_id="places")
    assert contract.version == "0.1.0"


# ------------------------------------------------------------------------- the publisher's national figure


def test_united_states_gets_the_label_the_contract_declares_national(setup: tuple[Registry, Engine]) -> None:
    reg, eng = setup
    out = _json(tools.get_series(reg, eng, condition="legionellosis", locations=["Michigan", "United States"],
                                 measure="rate", fmt="json"))  # fmt: skip
    rows = _rows(out)
    assert {r["location"] for r in rows} == {"Michigan", "Overall"}  # shown as the publisher labels it
    assert [r["value"] for r in rows if r["location"] == "Overall"] == [2.7]
    assert (
        f"toy_cases: 'Overall' is CDC's own national figure, the row shown for United States: {NATIONAL_NOTE}."
        in out["notes"]
    )
    assert not any("no rows for" in n for n in out["notes"])


def test_a_national_series_answers_united_states(setup: tuple[Registry, Engine]) -> None:
    reg, eng = setup
    for asked in ("United States", "US", "USA"):
        out = _json(
            tools.get_series(reg, eng, condition="Syphilis, nationwide", locations=[asked], fmt="json")
        )
        rows = _rows(out)
        assert [(r["location"], r["value"]) for r in rows] == [("United States", 50000)], asked
        assert not any("nothing" in n for n in out["notes"])


def test_no_note_says_nothing_is_shown_for_a_place_shown_above(setup: tuple[Registry, Engine]) -> None:
    reg, eng = setup
    out = _json(tools.get_series(reg, eng, condition="syphilis", locations=["Michigan"], fmt="json"))
    assert {r["location"] for r in _rows(out)} == {"Michigan"}
    assert not any("Michigan" in n and ("nothing" in n or "no rows" in n) for n in out["notes"])
    both = _json(
        tools.get_series(reg, eng, condition="syphilis", locations=["Michigan", "United States"], fmt="json")
    )
    assert {r["location"] for r in _rows(both)} == {"Michigan", "United States", "Overall"}
    assert not any("no rows for" in n or "nothing from it" in n for n in both["notes"])


def test_a_national_series_alone_declines_a_state_and_says_what_it_covers(
    setup: tuple[Registry, Engine],
) -> None:
    reg, eng = setup
    out = _json(tools.get_series(reg, eng, condition="Syphilis, nationwide", locations=["Texas"], fmt="json"))
    assert out["refused"] == "filter_matched_nothing"
    assert out["available"]["toy_cases places"] == "United States (the toy publisher's nationwide row)"
    assert any(n.startswith("United States: ") and "not one for Texas" in n for n in out["nearest_served"])


# ------------------------------------------------------------------------- territories, cities, countries


def test_a_national_figure_is_never_offered_for_a_territory(setup: tuple[Registry, Engine]) -> None:
    reg, eng = setup
    out = _json(
        tools.get_series(reg, eng, condition="Syphilis, nationwide", locations=["Puerto Rico"], fmt="json")
    )
    assert out["refused"] == "filter_matched_nothing"
    assert not any("United States" in n for n in out.get("nearest_served", []))


def test_a_place_counted_within_another_row_points_to_it(setup: tuple[Registry, Engine]) -> None:
    reg, eng = setup
    out = _json(
        tools.get_series(reg, eng, condition="legionellosis", locations=["Guam"], measure="rate", fmt="json")
    )
    assert out["refused"] == "filter_matched_nothing"
    assert any(
        n.startswith("Overall: ") and "counts Guam only within that row" in n for n in out["nearest_served"]
    )
    mixed = _json(tools.get_series(reg, eng, condition="legionellosis", locations=["Ohio", "Guam"], measure="rate",
                                   fmt="json"))  # fmt: skip
    assert any(
        "counts Guam only within its 'Overall' row" in n and "small territories" in n for n in mixed["notes"]
    )


def test_a_city_source_answers_its_city_however_written(setup: tuple[Registry, Engine]) -> None:
    reg, eng = setup
    for asked in ("Detroit", "City of Detroit"):
        out = _json(
            tools.get_series(reg, eng, condition="Measles (city of Detroit)", locations=[asked], fmt="json")
        )
        assert [(r["location"], r["value"]) for r in _rows(out)] == [("Detroit", 4)], asked


def test_a_city_or_county_points_to_its_state(setup: tuple[Registry, Engine]) -> None:
    reg, eng = setup
    for asked in ("Detroit", "Wayne County, Michigan"):
        out = _json(tools.get_series(reg, eng, condition="legionellosis", locations=[asked], measure="cases",
                                     fmt="json"))  # fmt: skip
        assert any(n.startswith("Michigan: ") for n in out["nearest_served"]), asked
    pooled = _json(tools.get_series(reg, eng, condition="Syphilis (pooled sites)", locations=["San Diego County, California"],
                                    fmt="json"))  # fmt: skip
    assert any("California" in n and "search_datasets" in n for n in pooled["nearest_served"])


def test_a_country_matches_its_iso3_code_when_the_dimension_declares_them(tmp_path: Path) -> None:
    semantic = SEMANTIC.replace(
        "{name: state, column: reporting_area, type: categorical, non_additive: false,",
        "{name: state, column: reporting_area, type: categorical, non_additive: false, place_codes: iso3166_alpha3,",
    )
    records = [
        {"states": "BRA", "year": "2023", "label": "Legionellosis", "m1": "5", "m2": "1.0"},
        {"states": "NGA", "year": "2023", "label": "Legionellosis", "m1": "6", "m2": "2.0"},
        {"states": "GEO", "year": "2023", "label": "Legionellosis", "m1": "7", "m2": "3.0"},
        {"states": "USA", "year": "2023", "label": "Legionellosis", "m1": "8", "m2": "4.0"},
    ]
    reg, eng = _engine(tmp_path, CONTRACT, semantic, records)
    out = _json(tools.get_series(reg, eng, condition="legionellosis", locations=["Brazil", "Nigeria",
                                 "Georgia (country)", "United States"], measure="rate", fmt="json"))  # fmt: skip
    got = {r["location"]: r["value"] for r in _rows(out)}
    assert got == {"Brazil": 1.0, "Nigeria": 2.0, "Georgia": 3.0, "United States": 4.0}
    assert not any("no rows" in n for n in out["notes"])
    # A bare 'Georgia' asked of a source that reports countries is both a US state and a country: it asks.
    unclear = _json(
        tools.get_series(
            reg, eng, condition="legionellosis", locations=["Georgia"], measure="rate", fmt="json"
        )
    )
    assert unclear["refused"] == "ambiguous_place"
    assert "Georgia (US state)" in unclear["message"] and "GEO" in unclear["message"]
    # Asked as the US state, it is not the country's row.
    state = _json(tools.get_series(reg, eng, condition="legionellosis", locations=["Georgia (US state)"],
                                   measure="rate", fmt="json"))  # fmt: skip
    assert state.get("refused") == "filter_matched_nothing"
    none = _json(
        tools.get_series(reg, eng, condition="legionellosis", locations=["Kenya"], measure="rate", fmt="json")
    )
    assert (
        "Brazil" in none["available"]["toy_cases places"]
        and "BRA" not in none["available"]["toy_cases places"]
    )


def test_a_long_place_list_says_how_many_more_and_how_to_ask() -> None:
    names = [f"Place {i:03d}" for i in range(120)]
    text = tools._place_list(names, "the distinct values of x in y")
    assert "Place 079" in text and "Place 080" not in text
    assert "and 40 more: ask for any place by its name" in text


# ------------------------------------------------------------------------- declarations are checked


def test_declarations_are_checked(tmp_path: Path) -> None:
    unknown = SEMANTIC_PLUS.replace("covers_place: Detroit", "covers_place: Atlantis")
    with pytest.raises(RegistryError, match="covers_place"):
        load_registry(write_registry(tmp_path / "a", contract=OVERALL_CONTRACT, semantic=unknown))
    no_reason = SEMANTIC_PLUS.replace(
        '    counted_within_reason: "the toy publisher shows small territories only in its national figure"\n',
        "",
    )
    with pytest.raises(RegistryError, match="counted_within"):
        load_registry(write_registry(tmp_path / "b", contract=OVERALL_CONTRACT, semantic=no_reason))


def test_the_national_label_is_translated_in_dbt(tmp_path: Path) -> None:
    reg = load_registry(write_registry(tmp_path / "r", contract=OVERALL_CONTRACT))
    cols = {name: sql for name, _t, sql, _d in transform_gen.derived_columns(reg.get("toy_cases").contract)}
    assert "reporting_area_national_note" in cols
    assert "WHEN 'OVERALL' THEN" in cols["reporting_area_national_note"]


# ------------------------------------------------------------------------- nndss set A, items 2 and 3


def test_each_row_carries_the_publishers_own_place_label(setup: tuple[Registry, Engine]) -> None:
    reg, eng = setup
    out = _json(tools.get_series(reg, eng, condition="legionellosis", locations=["Michigan", "United States"],
                                 measure="rate", fmt="json"))  # fmt: skip
    shown = {(r["location"], r["location_as_published"]) for r in _rows(out)}
    assert shown == {("Michigan", "MICHIGAN"), ("Overall", "Overall")}


def test_search_datasets_reads_a_place_name_as_its_level(setup: tuple[Registry, Engine]) -> None:
    reg, _ = setup
    for place, level in (("Michigan", "state"), ("United States", "nation"), ("Wayne County, Michigan", "county"),
                         ("Detroit", "city"), ("Brazil", "country"), ("state", "state")):  # fmt: skip
        assert tools.geography_level(place, {"nation", "state", "county", "city", "country"})[0] == level, (
            place
        )
    out = tools.search_datasets(reg, topic="legionellosis", geography="Michigan", fmt="json")
    assert isinstance(out, dict) and [r[0] for r in out["rows"]] == ["toy_cases"]
    assert out["notes"][0].startswith("Read geography 'Michigan' as a state")
    bad = tools.search_datasets(reg, topic="legionellosis", geography="Atlantis", fmt="json")
    assert isinstance(bad, dict) and bad["refused"] == "unknown_geography"
