"""dim_place: one row per place, existing keys kept, codes from Census ANSI and WHO staging when present."""

from __future__ import annotations

from pathlib import Path

import duckdb
import jinja2

from health_data_registry import geo
from health_data_registry import transform_gen as tg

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
        "('26', 'Michigan', 'MI'), ('13', 'Georgia', 'GA'), ('72', 'Puerto Rico', 'PR')"
        ") as t(state_fips, state_name, postal)"
    )
    con.execute(
        "create table int_census_ansi_county as select * from (values "
        "('26', '163', 'Wayne County'), ('09', '001', 'Fairfield County')"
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
    georgia_country = con.execute(
        "select place_name, iso_alpha3, who_region, parent_key from dim_place where place_key = 'GEO'"
    ).fetchone()
    assert georgia_country == ("Georgia", "GEO", "EUR", "WHO-EUR")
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


def test_every_source_says_how_its_place_labels_reach_dim_place() -> None:
    from health_data_registry.registry import load_registry, sources_without_place

    assert sources_without_place(load_registry(REPO)) == []


def test_unmapped_place_labels_are_queued_and_never_dropped() -> None:
    from health_data_registry.registry import load_registry

    sql = tg.unmapped_places_sql(load_registry(REPO))
    assert "flag_unmapped_places" in sql
    assert "as src\nleft join" in sql
    assert "cdc_fluview_ilinet" in sql
    assert "never dropped or guessed" in sql
    assert "having count(distinct place_key) = 1" in sql
