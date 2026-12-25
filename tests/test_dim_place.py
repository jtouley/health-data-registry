"""dim_place: one row per place, existing keys kept, codes from Census ANSI and WHO staging when present."""

from __future__ import annotations

import copy
import functools
import re
from pathlib import Path
from typing import Any

import duckdb
import jinja2
import pytest

from health_data_registry import geo, tools
from health_data_registry import transform_gen as tg
from health_data_registry.registry import label_key, load_registry

REPO = Path(__file__).resolve().parents[1]


def _render(sql: str, *, live_only: bool) -> str:
    """Compile dim_place SQL the way dbt does: var live_only_models and ref as the table name."""
    env = jinja2.Environment(
        autoescape=jinja2.select_autoescape(enabled_extensions=(), default_for_string=False),
    )
    return env.from_string(sql).render(
        var=lambda name, default=False: live_only if name == "live_only_models" else default,
        ref=lambda name: name,
    )


def _contract() -> object:
    return next(c for _p, c in tg.model_contracts(REPO) if c.id == "dim_place")


def test_dim_place_keeps_every_existing_key_and_fills_codes_from_staging() -> None:
    sql = tg.dim_place_sql(_contract())  # type: ignore[arg-type]
    con = duckdb.connect()
    con.execute(
        "create table int_census_county_pop as select * from (values "
        "('050', '26', '163', 'Wayne County', 2024), "
        "('050', '09', '110', 'Capitol Planning Region', 2024)"
        ") as t(sumlev, state_fips, county_fips, county_name, year)"
    )
    con.execute(
        "create table int_census_ansi_state as select * from (values "
        "('26', 'Michigan', 'MI'), ('13', 'Georgia', 'GA'), ('72', 'Puerto Rico', 'PR'), "
        "('69', 'Commonwealth of the Northern Mariana Islands', 'MP'), ('74', 'U.S. Minor Outlying Islands', 'UM')"
        ") as t(state_fips, state_name, postal)"
    )
    con.execute(
        "create table int_census_ansi_county as select * from (values "
        "('26', '163', 'Wayne County'), ('09', '001', 'Fairfield County'), ('74', '300', 'Midway Islands')"
        ") as t(state_fips, county_fips, county_name)"
    )
    con.execute(
        "create table int_who_gho_country as select * from (values "
        "('GEO', 'EUR'), ('USA', 'AMR'), ('HKG', cast(null as varchar))"
        ") as t(country_code, who_region)"
    )
    con.execute(f"create table dim_place as {_render(sql, live_only=True)}")
    keys = {k for (k,) in con.execute("select place_key from dim_place").fetchall()}
    assert geo.fixed_keys() <= keys
    assert {"US-26163", "US-09110", "US-09001", "US-26163/detroit", "US-36/nyc", "GEO", "USA"} <= keys
    michigan = con.execute(
        "select place_name, iso_3166_2, fips, postal from dim_place where place_key = 'US-26'"
    ).fetchone()
    assert michigan == ("Michigan", "US-MI", "26", "MI")
    # The list's own name stays (sources write it), whatever Census's formal one is.
    assert con.execute("select place_name from dim_place where place_key = 'US-69'").fetchone() == (
        "Northern Mariana Islands",
    )
    # One place, one key: the Minor Outlying Islands stay UMI, and their county rows sit under it.
    assert "US-74" not in keys
    assert con.execute("select parent_key from dim_place where place_key = 'US-74300'").fetchone() == ("UMI",)
    georgia_country = con.execute(
        "select place_name, iso_alpha3, who_region, parent_key from dim_place where place_key = 'GEO'"
    ).fetchone()
    assert georgia_country == ("Georgia", "GEO", "EUR", None)  # a country is part of no place, WHO or not
    usa = con.execute("select iso_alpha3, who_region from dim_place where place_key = 'USA'").fetchone()
    assert usa == ("USA", "AMR")
    # No key is dropped when WHO and ANSI staging are empty: the contract spine still lists them.
    empty = duckdb.connect()
    empty.execute(
        "create table int_census_county_pop as select * from (values "
        "('050', '26', '163', 'Wayne County', 2024)"
        ") as t(sumlev, state_fips, county_fips, county_name, year)"
    )
    empty.execute(
        "create table int_census_ansi_state as select * from (values "
        "(cast(null as varchar), cast(null as varchar), cast(null as varchar))"
        ") as t(state_fips, state_name, postal) where false"
    )
    empty.execute(
        "create table int_census_ansi_county as select * from (values "
        "(cast(null as varchar), cast(null as varchar), cast(null as varchar))"
        ") as t(state_fips, county_fips, county_name) where false"
    )
    empty.execute(f"create table dim_place as {_render(sql, live_only=False)}")
    empty_keys = {k for (k,) in empty.execute("select place_key from dim_place").fetchall()}
    assert geo.fixed_keys() <= empty_keys
    assert "US-26163" in empty_keys


def test_dim_place_reads_the_sources_its_contract_names() -> None:
    """Hard rule 16: the generator holds no dataset id."""
    contract = _contract()
    declared = next(cp for cp in contract.raw["customProperties"] if cp["property"] == "inputs")["value"]  # type: ignore[attr-defined]
    renamed = copy.deepcopy(contract)
    for cp in renamed.raw["customProperties"]:  # type: ignore[attr-defined]
        if cp["property"] == "inputs":
            cp["value"] = {role: f"other_{role}" for role in declared}
    sql = tg.dim_place_sql(renamed)  # type: ignore[arg-type]
    assert all(f"ref('int_other_{role}')" in sql for role in declared)
    assert not [source for source in declared.values() if f"int_{source}" in sql]


def test_every_source_says_how_its_place_labels_reach_dim_place() -> None:
    from health_data_registry.registry import load_registry, sources_without_place

    assert sources_without_place(load_registry(REPO)) == []


@functools.cache
def _contracts() -> list[tuple[Path, Any]]:
    """The repo's model contracts, parsed once for every queue test."""
    return tg.model_contracts(REPO)


def _queue(dataset: str, rows: str, columns: str) -> set[str]:
    """One source's part of flag_unmapped_places, run over a few synthetic rows and a small dim_place."""

    registry = load_registry(REPO)
    ds = registry.get(dataset)
    spec = tg._derived_keys(_contracts()).get(dataset)
    part = tg._unmapped_place_part(ds) if spec is None else tg._unmapped_derived_part(ds, spec)
    con = duckdb.connect()
    con.execute(
        "create table dim_place as select * from (values "
        "('US-13', 'Georgia', 'state', 'GA'), ('GEO', 'Georgia', 'country', null), "
        "('US-69', 'Northern Mariana Islands', 'state', 'MP'), ('US-26163', 'Wayne County', 'county', null)"
        ") as t(place_key, place_name, place_level, postal)"
    )
    con.execute(f"create table int_{dataset} as select * from (values {rows}) as t({columns})")
    for note in tg._partial_notes(ds):  # empty: every label here is a whole place
        con.execute(f"alter table int_{dataset} add column {note} varchar")
    if spec is None:  # the queue reads the source's labels already resolved
        keys = next(sql for path, sql in tg.place_key_models(ds).items() if path.suffix == ".sql")
        con.execute(f"create table {tg.place_key_model_name(ds)} as {_render(keys, live_only=False)}")
    return {label for _ds, label, _n in con.execute(_render(part, live_only=False)).fetchall()}


def test_the_queue_holds_only_labels_that_reach_no_place() -> None:
    assert _queue("cdc_svi_county", "('26163'), ('26999')", "county_fips") == {"26999"}
    rows = "('050', '26', '999'), ('050', '26', '163')"
    assert _queue("census_county_pop", rows, "sumlev, state_fips, county_fips") == {"050 26 999"}
    # A declared state label never matches the country of the same name; a territory's own name matches.
    assert _queue(
        "cdc_tb_reporting_areas",
        "('Georgia'), ('Northern Mariana Islands'), ('Atlantis')",
        "reporting_area",
    ) == {"Atlantis"}
    assert _queue("cdc_covidnet_clinical", "('COVID-NET'), ('Atlantis')", "state") == {"Atlantis"}


def test_a_source_that_declares_no_places_still_matches_by_name_and_postal_code() -> None:
    assert _queue("cdc_nors_outbreaks", "('Georgia'), ('Atlantis')", "state") == {"Atlantis"}
    assert _queue("cdc_arbonet_wnv", "('GA'), ('MP'), ('ZZ')", "state") == {"ZZ"}


def test_unmapped_place_labels_are_queued_and_never_dropped() -> None:

    reg = load_registry(REPO)
    sql = tg.unmapped_places_sql(reg)
    keys = tg.place_key_models(reg.get("cdc_fluview_ilinet"))
    match = next(text for path, text in keys.items() if path.suffix == ".sql")
    assert "flag_unmapped_places" in sql
    assert "as src\nleft join" in match
    assert "ref('int_cdc_fluview_ilinet_place_keys')" in sql
    assert "cdc_fluview_ilinet" in sql
    assert "never dropped or guessed" in sql
    assert "having count(distinct place_key) = 1" in match


def test_the_queue_explains_a_derived_key_left_empty() -> None:
    """Where a mart derives its own key, the queue reads that derivation, not the source's state label. A marker
    the mart declares as no place (a suppressed or unknown county) is nothing to map."""
    rows = "('26163'), ('26999'), ('Unknown'), ('Suppressed')"
    assert _queue("cdc_lyme_county", rows, "fips") == {"26999"}


@pytest.mark.parametrize(
    "dataset", ["cdc_nndss_annual_tables", "cdc_nis_child_coverage", "who_gho_tb_incidence"]
)
def test_a_declaration_made_for_matching_says_nothing_about_coverage(dataset: str) -> None:
    """Listing labels for dim_place claims no place: whether the source covers Puerto Rico, Guam or Taiwan stays
    unknown (hard rules 1 and 2)."""
    from health_data_registry import coverage

    held = coverage.declared_coverage(load_registry(REPO).get(dataset))
    assert [held.holds(key) for key in ("US-72", "US-66", "US-26", "TWN")] == [None] * 4


def test_every_mart_has_the_place_key_or_says_why_not() -> None:
    """A new mart can't miss place_key silently: it carries the column, or its contract says it has no place, or
    declares noPlaceKey with the reason (the marts query_sql serves over stored reads among them)."""
    silent = []
    for _path, contract in tg.model_contracts(REPO):
        if tg.model_layer(contract) != "marts" or contract.id == tg.DIM_PLACE_MODEL:
            continue
        keyed = tg._mart_prop(contract, tg.PLACE_KEY) is not None
        none = "none" in ((tg.conformed_dimensions(contract) or {}).get("place") or {})
        excused = str(tg._schema_props(contract).get("noPlaceKey") or "").strip()
        if tg.stored_read_sources(contract):
            assert excused and not keyed, contract.id
        if not (keyed or none or excused):
            silent.append(contract.id)
        assert not (keyed and excused), contract.id
    assert silent == []


def test_a_fixed_place_never_keys_a_row_about_a_part_of_it() -> None:
    """A source with one declared place gives its mart that key only where a row is that place. Where the source
    contract declares a finer unit (a column for a ZIP code, census tract, district, neighbourhood, sewershed or
    facility, or a grain that says so), the mart says which rows are the place (placeKeyWhere) or takes no key
    (noPlaceKey). Contracts mark no column as a finer place, so this reads their column names and grain: a finer
    unit named some other way is for review to catch."""
    finer = re.compile(
        r"(?<![a-z])(zip|census tract|tract|district|neighbou?rhood|sewershed|facility)(?![a-z])"
    )
    registry, checked = load_registry(REPO), {}
    for _path, contract in _contracts():
        source = tg.mart_source(contract)
        if source is None or tg.model_layer(contract) != "marts" or tg.mart_view(contract) is not None:
            continue
        ds = registry.get(source)
        if ds.contract.conformed is None or ds.contract.conformed.match != "fixed":
            continue
        obj = ds.contract.raw["schema"][0]
        declared = [p["name"] for p in obj["properties"]] + [obj.get("dataGranularityDescription") or ""]
        if not finer.search(" ".join(declared).lower().replace("_", " ")):
            continue
        props = tg._schema_props(contract)
        if props.get(tg.NO_PLACE_KEY):
            checked[source] = tg.NO_PLACE_KEY
            assert tg._mart_prop(contract, tg.PLACE_KEY) is None, source
        else:
            assert props.get(tg.PLACE_KEY_WHERE), f"{contract.id} gives rows about part of a place its key"
            checked[source] = tg.PLACE_KEY_WHERE
            sql = tg.mart_sql(contract, str(_path), registry)
            assert re.search(r"case when .+ then 'US-[^']+' end as \"place_key\"", sql), source
    assert set(checked.values()) == {tg.NO_PLACE_KEY, tg.PLACE_KEY_WHERE}  # both kinds are in the repo today


@pytest.mark.parametrize(
    ("label", "key"),
    [
        ("US Virgin Islands", "US-78"),
        ("U.S. VIRGIN ISLANDS", "US-78"),
        ("Commonwealth of the Northern Mariana Islands", "US-69"),
        ("Commonwealth of Northern Mariana Islands", "US-69"),
        (
            "Virgin Islands",
            None,
        ),  # which ones is said, if at all, in the contract of the source that prints it
    ],
)
def test_a_territorys_other_official_name_is_keyed_and_no_question_reads_it(
    label: str, key: str | None
) -> None:
    # #1151: the Census Bureau prints both names for each code.
    aliases = {label_key(a): k for a, k in geo.label_aliases().items()}
    assert aliases.get(label_key(label)) == key
    assert geo.place(label) is None


def test_a_territorys_alias_is_refused_for_questions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    text = (REPO / geo.PLACE_CONTRACT).read_text(encoding="utf-8")
    allowed = "{alias: u.s. virgin islands, key: US-78, readIn: [labels]}"
    assert allowed in text
    path = tmp_path / geo.PLACE_CONTRACT
    path.parent.mkdir(parents=True)
    path.write_text(
        text.replace(allowed, allowed.replace("[labels]", "[labels, questions]")), encoding="utf-8"
    )
    monkeypatch.setenv("HDR_REGISTRY", str(tmp_path))
    geo._load.cache_clear()
    try:
        with pytest.raises(RuntimeError, match="for labels only, another territory"):
            geo.label_aliases()
    finally:
        monkeypatch.undo()
        geo._load.cache_clear()


@pytest.mark.parametrize(
    ("source", "label", "asked", "same"),
    [
        ("cdc_nndss_weekly", "U.S. VIRGIN ISLANDS", "United States Virgin Islands", True),
        ("cdc_nndss_weekly", "Commonwealth of Northern Mariana Islands", "Northern Mariana Islands", True),
        ("cdc_fluview_ilinet", "Virgin Islands", "U.S. Virgin Islands", True),
        (
            "cdc_fluview_ilinet",
            "Commonwealth of the Northern Mariana Islands",
            "Northern Mariana Islands",
            True,
        ),
        ("cdc_sti_state_rates", "US Virgin Islands", "Virgin Islands", False),  # which ones isn't guessed
        ("cdc_fluview_ilinet", "Virgin Islands", "British Virgin Islands", False),
        ("cdc_fluview_ilinet", "Virginia", "U.S. Virgin Islands", False),
    ],
)
def test_a_question_finds_a_territory_by_any_of_its_official_names(
    source: str, label: str, asked: str, same: bool
) -> None:
    ds = load_registry(REPO).get(source)
    series = next(s for s in ds.semantic.series if s.location_dimension)
    column = ds.contract.column(ds.semantic.dimension(str(series.location_dimension)).column)
    key = tools._place_key(column)
    assert (key(label) == key(asked)) is same


def test_ilinet_keys_its_new_york_city_rows_to_the_city_and_claims_no_coverage() -> None:
    """(#1151) New York City isn't a state, so the match by state name left its rows with no place."""
    from health_data_registry import coverage

    assert _queue("cdc_fluview_ilinet", "('New York City'), ('Atlantis')", "region") == {"Atlantis"}
    ds = load_registry(REPO).get("cdc_fluview_ilinet")
    keys = next(sql for path, sql in tg.place_key_models(ds).items() if path.suffix == ".sql")
    con = duckdb.connect()
    con.execute(
        "create table dim_place as select * from (values ('US-36', 'New York', 'state', 'NY')) "
        "as t(place_key, place_name, place_level, postal)"
    )
    con.execute(
        "create table int_cdc_fluview_ilinet as select * from (values ('New York City'), ('New York')) "
        "as t(region)"
    )
    got = dict(con.execute(f"select region, place_key from ({_render(keys, live_only=False)})").fetchall())
    assert got == {"New York City": "US-36/nyc", "New York": "US-36"}
    assert coverage.declared_coverage(ds).place_keys is None
