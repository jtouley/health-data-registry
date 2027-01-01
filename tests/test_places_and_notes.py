"""Places, notes and refusals from the independent review (findings 5, 6, 7, 9, 11; source research b, c)."""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import duckdb
import pytest

from health_data_registry import analysis, geo, published, tools
from health_data_registry.query import Engine, _cell_flag_sql
from health_data_registry.registry import Registry, RegistryError, UnknownDataset, load_registry
from health_data_registry.store import build_snapshot, write_ndjson
from health_data_registry.tools import Result
from tests.conftest import CATALOG, CONTRACT, RECORDS, SEMANTIC, raw_fetch, write_registry

# Ohio's rows cover only part of the state; a third series is one pooled figure with no place breakdown.
PARTIAL_CONTRACT = CONTRACT.replace(
    "customProperties: [{property: role, value: dimension}, {property: sourceField, value: states}]",
    "customProperties:\n"
    "          - {property: role, value: dimension}\n"
    "          - {property: sourceField, value: states}\n"
    '          - {property: partialPlaces, value: {"OHIO": "the Ohio sites only, not the whole state"}}',
).replace(
    '  - {property: unreliableRule, value: {kind: none, description: "None stated (toy)."}}\n',
    "  - {property: unreliableRule, value: {kind: min_count, threshold: 20, description: "
    '"Rates from fewer than 20 cases are flagged."}}\n',
)
POOLED_SEMANTIC = (
    SEMANTIC
    + """\
  - condition: syphilis
    label: Syphilis (pooled sites)
    metric: case_count
    measure: cases
    filters: {condition: Syphilis}
    place_coverage: the toy sites combined, not by state
    time_dimension: year
"""
)


@pytest.fixture
def setup(tmp_path: Path) -> tuple[Registry, Engine]:
    reg = load_registry(
        write_registry(tmp_path / "reg", contract=PARTIAL_CONTRACT, semantic=POOLED_SEMANTIC, catalog=CATALOG)
    )
    lake = tmp_path / "lake"
    lake.mkdir()
    f = tmp_path / "p.ndjson"
    write_ndjson(f, RECORDS)
    build_snapshot(
        lake, reg.get("toy_cases"), [raw_fetch("https://data.cdc.gov/resource/t.json", RECORDS)], [f]
    )
    return reg, Engine(registry=reg, lake=lake)


def _json(out: Any) -> dict[str, Any]:
    assert isinstance(out, dict)
    return out


# ---------------------------------------------------------------- 5: a source with no place breakdown


def test_places_asked_of_a_pooled_source_return_nothing_with_a_plain_note(
    setup: tuple[Registry, Engine],
) -> None:
    reg, eng = setup
    out = _json(
        tools.get_aligned_with_gbd(reg, eng, condition="syphilis", locations=["Michigan"], fmt="json")
    )
    # Only the state-level series answers; the pooled figure is never passed off as Michigan.
    assert {r[2] for r in out["rows"]} == {"Michigan"}
    assert (
        "Also served, as one figure for a whole area rather than by place (ask again without places to see it): "
        "Syphilis (pooled sites) (toy_cases)." in out["notes"]
    )
    assert not any("nothing is shown for Michigan" in n for n in out["notes"])
    series = _json(tools.get_series(reg, eng, condition="syphilis", locations=["Michigan"], fmt="json"))
    assert all(r[9] == "Syphilis" for r in series["rows"])


def test_a_pooled_source_never_gets_a_gbd_location(setup: tuple[Registry, Engine]) -> None:
    reg, eng = setup
    out = _json(tools.get_aligned_with_gbd(reg, eng, condition="syphilis", fmt="json"))
    pooled = [r for r in out["rows"] if r[2] == "the toy sites combined, not by state"]
    assert pooled and all(r[0] == "" and r[1] == "" and r[-1] == "" for r in pooled)
    assert "as published" not in str(out)
    assert any("is one figure for the toy sites combined, not by state, so it has no GBD location" in n
               for n in out["notes"])  # fmt: skip


# ---------------------------------------------------------------- 6: partial places


def test_partial_places_are_not_keyed_to_a_whole_state(setup: tuple[Registry, Engine]) -> None:
    reg, eng = setup
    out = _json(tools.get_aligned_with_gbd(reg, eng, condition="legionellosis", locations=["Michigan", "Ohio"],
                                           fmt="json"))  # fmt: skip
    cols = out["columns"]
    rows = [dict(zip(cols, r, strict=True)) for r in out["rows"] if r[cols.index("measure")] == "cases"]
    ohio = [r for r in rows if r["location_as_published"] == "Ohio"]
    assert ohio and all(r["gbd_location_name"] == "" and r["fips"] == "" and r["suggested_gbd_call"] == ""
                        for r in ohio)  # fmt: skip
    assert all("partial_geography" in r["gbd_reasons"].split(";") for r in ohio)
    mich = [r for r in rows if r["location_as_published"] == "Michigan"]
    assert mich and all(r["gbd_location_name"] == "Michigan" for r in mich)
    # Keyed to the state, with no call: GBD's pathogen lookup has no incidence measure (#902).
    assert all("partial_geography" not in r["gbd_reasons"] and "measure_unsupported" in r["gbd_reasons"]
               for r in mich)  # fmt: skip
    assert (
        "toy_cases: 'Ohio' is the Ohio sites only, not the whole state, so it is not keyed to a GBD location."
        in (out["notes"])
    )
    series = _json(tools.get_series(reg, eng, condition="legionellosis", locations=["Ohio"], fmt="json"))
    assert "toy_cases: 'Ohio' here is the Ohio sites only, not the whole state." in series["notes"]


def test_aligned_carries_the_same_dataset_notes_as_get_series(setup: tuple[Registry, Engine]) -> None:
    reg, eng = setup
    aligned = _json(tools.get_aligned_with_gbd(reg, eng, condition="legionellosis", locations=["Michigan"],
                                               fmt="json"))  # fmt: skip
    series = _json(tools.get_series(reg, eng, condition="legionellosis", locations=["Michigan"], fmt="json"))
    shared = [n for n in series["notes"] if n.startswith("toy_cases: ")]
    assert shared and all(n in aligned["notes"] for n in shared)


def test_wildcard_partial_place_and_registry_checks(tmp_path: Path) -> None:
    star = CONTRACT.replace(
        "{property: role, value: dimension}, {property: sourceField, value: states}",
        "{property: role, value: dimension}, {property: sourceField, value: states}, "
        '{property: partialPlaces, value: {"*": "a site catchment"}}',
    )
    reg = load_registry(write_registry(tmp_path / "a", contract=star))
    col = reg.get("toy_cases").contract.column("reporting_area")
    assert col.partial_note("Michigan") == "a site catchment"
    plain = load_registry(write_registry(tmp_path / "b")).get("toy_cases").contract.column("reporting_area")
    assert plain.partial_note("Michigan") is None
    empty = star.replace('{"*": "a site catchment"}', '{"*": ""}')
    with pytest.raises(RegistryError, match="non-empty text"):
        load_registry(write_registry(tmp_path / "c", contract=empty))
    stray = CONTRACT.replace(
        "{property: role, value: measure}, {property: sourceField, value: m2}",
        '{property: role, value: measure}, {property: sourceField, value: m2}, {property: flagCodes, value: {"U": "x"}}',
    )
    with pytest.raises(RegistryError, match="flags no column"):
        load_registry(write_registry(tmp_path / "d", contract=stray))


# ---------------------------------------------------------------- 7: no silent truncation


def test_every_row_is_returned_and_none_is_cut(setup: tuple[Registry, Engine]) -> None:
    """The maintainer's decision of 12 Dec 2026: no row cap stops an answer. Every place and period comes back,
    and nothing says a table was cut off or refused for its size."""
    reg, eng = setup
    out = _json(tools.get_series(reg, eng, condition="legionellosis", measure="cases", fmt="json"))
    assert out["rows"] and not any("cut off part way" in n or "rows are shown" in n for n in out["notes"])
    raw = eng.query_metric("toy_cases", "case_count", group_by=["state", "condition"])
    assert "truncated" not in raw and raw["row_count"] == len(raw["rows"]) > 1
    every = eng.query_sql("SELECT reporting_area, year, condition FROM toy_cases")
    assert "LIMIT" not in every["sql"] and every["row_count"] == len(every["rows"]) > 1


# ---------------------------------------------------------------- 9, 11: place aliases, plain refusals


def test_total_is_not_the_united_states() -> None:
    assert geo.place("TOTAL") is None and geo.place("Total") is None
    us = geo.place("U.S. Residents")
    assert us is not None and us.name == "United States"


def test_only_the_registry_unknown_dataset_message_is_echoed(registry: Registry) -> None:
    with pytest.raises(UnknownDataset) as e:
        registry.get("nope")
    assert (
        tools.plain(e.value)
        == "unknown dataset 'nope'; catalogued: toy_cases. Use search_datasets to see what is available."
    )
    leaked = tools.plain(KeyError("internal_column_name"))
    assert "internal_column_name" not in leaked and leaked.startswith(
        "The data for this question couldn't be read"
    )


# ---------------------------------------------------------------- source research b, c


def test_caveats_name_the_c_auris_source_and_the_unreliable_rule(setup: tuple[Registry, Engine]) -> None:
    reg, eng = setup
    rows = _json(tools.list_caveats(reg, fmt="json"))["rows"]
    assert ["toy_cases", "unreliable values", "Rates from fewer than 20 cases are flagged."] in rows
    # The C. auris note is NNDSS's own caveat, in its catalog entry: listed for that source, never for every one.
    nndss = _json(tools.list_caveats(load_registry(), source_id="cdc_nndss_weekly", fmt="json"))["rows"]
    text = " ".join(r[2] for r in nndss)
    assert "MMWR week the health department assigns" in text and "isolates rather than cases" in text
    # Other CDC pages' counting is not checked here, so it is said as something to check, never as a fact.
    assert "check how each counts before comparing them" in text
    assert "C. auris tracking page" not in " ".join(r[2] for r in rows)
    info = _json(tools.describe_dataset(reg, "toy_cases", eng, fmt="json"))
    assert info["unreliable_values"] == "Rates from fewer than 20 cases are flagged."
    plain = load_registry(write_registry(Path(str(reg.root) + "-plain")))
    assert ["toy_cases", "unreliable values", "None stated (toy)."] in _json(
        tools.list_caveats(plain, fmt="json")
    )["rows"]
    assert "Values marked unreliable or suppressed: None stated (toy)." in str(
        tools.describe_dataset(plain, "toy_cases")
    )


# ---------------------------------------------------------------- staff review: geography basis, denominators


def test_unresolved_geography_basis_blocks_gbd_keys(tmp_path: Path) -> None:
    blocked = CONTRACT.replace(
        "  - {property: openQuestions",
        '  - {property: geographyBasis, value: "unresolved: facility location or patient residence"}\n'
        '  - {property: rateDenominator, value: "residents per 100,000"}\n'
        "  - {property: openQuestions",
    )
    reg = load_registry(write_registry(tmp_path / "reg", contract=blocked))
    lake = tmp_path / "lake"
    lake.mkdir()
    f = tmp_path / "p.ndjson"
    write_ndjson(f, RECORDS)
    build_snapshot(
        lake, reg.get("toy_cases"), [raw_fetch("https://data.cdc.gov/resource/t.json", RECORDS)], [f]
    )
    eng = Engine(registry=reg, lake=lake)
    out = _json(
        tools.get_aligned_with_gbd(reg, eng, condition="legionellosis", locations=["Michigan"], fmt="json")
    )
    assert out["rows"] and all(r[0] == "" and r[1] == "" and r[-1] == "" for r in out["rows"])
    notes = out["notes"]
    assert any("(GBD is by residence), so they aren't compared." in n for n in notes)
    assert "toy_cases: places are by unresolved: facility location or patient residence." in notes
    assert "toy_cases: rate denominator: residents per 100,000." in notes
    assert not any("as real" in n for n in notes)
    assert any(
        "establish how the two differ in case definition, ascertainment, geography" in n for n in notes
    )
    text = str(tools.describe_dataset(reg, "toy_cases"))
    assert "Places are by: unresolved: facility location or patient residence" in text
    assert "Rate denominator: residents per 100,000" in text


@pytest.mark.parametrize(
    ("asked", "code"),
    [("Kenya", "KEN"), ("ken", "KEN"), ("Turkey", "TUR"), ("Türkiye", "TUR"), ("South Korea", "KOR"),
     ("Iran", "IRN"), ("The Gambia", "GMB"), ("African Region", "AFR"), ("Georgia (country)", "GEO"),
     ("Georgia", None), ("Michigan", None), ("Korea", None), ("Nowhere", None)],
)  # fmt: skip
def test_a_country_is_read_by_name(asked: str, code: str | None) -> None:
    """A name that is also a US state's is the state; one two countries share is no country."""
    assert geo.country_code(asked) == code


def test_a_who_code_is_shown_by_name() -> None:
    assert geo.country_label("KEN") == "Kenya" and geo.country_label("GEO") == "Georgia (country)"
    assert geo.country_label("WB_LMI") is None
    # The same place on both lists keeps its plain name, and so its GBD location; only a different place is marked.
    assert geo.country_label("USA") == "United States" and geo.country_label("PRI") == "Puerto Rico"


def test_who_rows_match_the_places_asked_and_keep_a_gbd_name() -> None:
    col = load_registry().get("who_gho_tb_incidence").contract.column("spatial_dim")
    raw = ["USA", "PRI", "GEO", "KEN"]
    asked = ["United States", "Puerto Rico", "Kenya", "India"]
    out, missing = tools._match_countries(col, raw, asked)
    assert out == {"USA": "United States", "PRI": "Puerto Rico", "KEN": "Kenya"} and missing == ["India"]
    assert all(geo.place(out[code]) is not None for code in ("USA", "PRI"))
    assert tools._match_countries(col, raw, ["Georgia"])[0] == {}  # the US state


@pytest.mark.parametrize(("alias", "key"), [("south korea", "KRO"), ("kenya", "UGA")])
def test_a_country_alias_must_name_a_listed_country_that_no_other_has(
    monkeypatch: pytest.MonkeyPatch, alias: str, key: str
) -> None:
    declared = dict(geo._declared_places())
    monkeypatch.setattr(
        geo, "_declared_places", lambda: {**declared, "countryAliases": [{"alias": alias, "key": key}]}
    )
    with pytest.raises(RuntimeError, match="country alias"):
        geo._country_codes.__wrapped__()


@pytest.mark.parametrize(
    ("asked", "same"),
    [("Detroit", True), ("City of Detroit", True), ("Detroit, MI", True), ("Detroit, Michigan", True),
     ("Detroit, Texas", False), ("Michigan", False), ("Wayne County, Michigan", False), ("Nowhere", False)],
)  # fmt: skip
def test_the_words_that_name_one_city(asked: str, same: bool) -> None:
    assert geo.same_place(asked, "Detroit") is same


def test_a_figure_for_one_city_answers_for_it_and_no_other_place() -> None:
    """The Detroit Health Department's sources have one figure, for Detroit, as their contracts declare."""
    reg = load_registry()
    for source in (
        "detroit_dhd_resp_ed_weekly",
        "detroit_dhd_covid_archive_daily",
        "detroit_dhd_resp_ed_demographics",
        "detroit_dhd_resp_immunization",
        "detroit_dhd_measles_cases",
        "detroit_dhd_measles_vaccination",
        "detroit_dhd_covid_zip",
        "detroit_dhd_covid_vax_age",
        "detroit_dhd_covid_vax_sex",
        "detroit_dhd_covid_hospital",
        "detroit_dhd_ehe",
        "detroit_dhd_ryan_white",
    ):
        ds = reg.get(source)
        assert {p.key for p in ds.contract.conformed_places} == {"US-26163/detroit"}
        # A series read by a place column of its own (the measles map's ZIP codes) is by place, not the one figure.
        for s in (x for x in ds.semantic.series if x.location_dimension is None):
            assert not tools.not_by_place(s, ["Detroit"]) and tools.not_by_place(s, ["Michigan"])
            assert tools.elsewhere(s, ["Detroit", "Michigan"]) == ["Michigan"]


def test_a_figure_for_michigan_answers_for_it_and_no_other_place() -> None:
    """MDHHS statewide dashboard sources have one figure, for Michigan, as their contracts declare."""
    reg = load_registry()
    for source in (
        "mdhhs_resp_imm_summary",
        "mdhhs_resp_imm_covid_state_coverage",
        "mdhhs_resp_imm_flu_state_coverage",
        "mdhhs_resp_admissions",
        "mdhhs_resp_ed_overall",
    ):
        ds = reg.get(source)
        assert {p.key for p in ds.contract.conformed_places} == {"US-26"}
        for s in ds.semantic.series:
            assert not tools.not_by_place(s, ["Michigan"]) and tools.not_by_place(s, ["Ohio"])
            assert tools.elsewhere(s, ["Michigan", "Ohio"]) == ["Ohio"]


@pytest.mark.parametrize("source", ["mdhhs_resp_imm_rsv_infant", "mdhhs_resp_imm_rsv_older"])
def test_a_source_with_county_maps_declares_the_state_and_each_county(source: str) -> None:
    keys = {p.key for p in load_registry().get(source).contract.conformed_places}
    assert {"US-26", "US-26163"} <= keys


def test_detroit_asked_with_another_place_still_gets_its_figure() -> None:
    class Eng:
        def query_metric(self, *_: Any, **__: Any) -> dict[str, Any]:
            return {"columns": [s.time_dimension, s.metric], "rows": [[date(2026, 10, 3), 0.01]]}

    ds = load_registry().get("detroit_dhd_resp_ed_weekly")
    s = ds.semantic.series[0]
    points, missing = published.read(cast(Any, Eng()), ds, s, ["Detroit", "Michigan"], None, None)
    assert [p.value for p in points] == [0.01] and len(missing) == 1 and missing[0].startswith("Michigan (")
    points, missing = published.read(cast(Any, Eng()), ds, s, ["Michigan"], None, None)
    assert points == [] and len(missing) == 1


@pytest.mark.parametrize("own_rows", [[["ratio", 2.0]], []])
def test_counts_with_no_ratio_give_way_only_to_a_figure_the_publisher_has(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, own_rows: list[list[Any]]
) -> None:
    """One side has a rate and the other no population: no ratio, so the publisher's own rates are used, if any."""
    reg = load_registry()
    ds = reg.get("detroit_dhd_resp_ed_weekly")
    held = [["rate per 100,000: Ohio 2023", 1.5], ["rate per 100,000: Ohio 1990", None]]
    monkeypatch.setattr(published, "matches", lambda *_: [(ds, ds.semantic.series[0])])
    monkeypatch.setattr(
        analysis, "_compare_rates_counts", lambda *_, **__: Result(["what", "estimate"], held, [])
    )
    monkeypatch.setattr(
        published, "compare_rates", lambda *_, **__: Result(["what", "estimate"], own_rows, [])
    )
    out = analysis.compare_rates(
        reg,
        Engine(registry=reg, lake=tmp_path, hub=None, fetch_at_run_time=False),
        condition="x",
        location="Ohio",
        year=2023,
        other_year=1990,
        fmt="json",
    )
    assert isinstance(out, dict) and [r[:2] for r in out["rows"]] == (own_rows or held)


def test_place_is_must_be_a_place_the_contract_declares(tmp_path: Path) -> None:
    semantic = POOLED_SEMANTIC.replace(
        "    place_coverage: the toy sites combined, not by state\n",
        "    place_coverage: the City of Detroit\n    place_is: Detroit\n",
    )
    write_registry(tmp_path, semantic=semantic)
    with pytest.raises(RegistryError, match="no place the contract's conformedDimensions declares"):
        load_registry(tmp_path)


def test_a_label_the_contract_maps_to_a_place_is_asked_for_by_that_place(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ds = load_registry().get("detroit_dhd_epi_annual")
    s = ds.semantic.series[0]
    eng = cast(Any, SimpleNamespace(distinct_values=lambda *_: ["Detroit Case Rate", "Michigan Case Rate"]))
    both = {"Detroit Case Rate": "Detroit", "Michigan Case Rate": "Michigan"}
    assert tools._match_places(eng, ds, s, ["Detroit", "Michigan"]) == (both, [])
    assert tools._match_places(eng, ds, s, []) == (both, [])
    assert tools._match_places(eng, ds, s, ["Ohio"]) == ({}, ["Ohio"])
    # and a question about Ohio never opens the six dashboard pages ahead of time
    assert tools._reads_for(ds, s, ["Detroit"]) and not tools._reads_for(ds, s, ["Ohio"])


def test_a_daily_count_is_read_by_year_and_a_part_year_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    reg = load_registry()
    ds = reg.get("detroit_dhd_covid_archive_daily")
    s = ds.semantic.series[0]
    days = [["2021-01-01", 20, None, 0], ["2021-06-01", None, "<16", 1], ["2021-12-31", 30, None, 0],
            ["2022-01-01", 40, None, 0], ["2022-03-02", 50, None, 0], ["2023-05-01", None, "<16", 1]]  # fmt: skip
    out = {
        "columns": ["disease_date", "cases", "flag", "suppressed_rows"],
        "rows": days,
        "source": {},
        "method": "",
    }
    fetched = SimpleNamespace(retrieved_at="2026-11-24T12:00:00+00:00")
    eng = cast(
        Any, SimpleNamespace(registry=reg, query_metric=lambda *a, **k: out, manifest=lambda _id: fetched)
    )
    rows, missing = analysis.read_series(eng, ds, s, ["Detroit"], None, None)
    assert missing == [] and [(o.year, o.value, o.suppressed) for o in rows] == [
        (2021, 50, 1),
        (2022, 90, 0),
        (2023, None, 1),
    ]
    assert rows[0].status == "" and rows[1].status == "provisional: covers only through 2022-03-02"
    assert {o.place for o in rows} == {"Detroit"}


@pytest.mark.parametrize(
    ("asked", "state"),
    [("Detroit", "Michigan"), ("Wayne County, Michigan", "Michigan"), ("Orange County (CA)", "California"),
     ("Michigan", None), ("United States", None), ("Kenya", None)],
)  # fmt: skip
def test_a_gbd_call_for_a_county_or_city_names_its_state(asked: str, state: str | None) -> None:
    assert tools._gbd_places([asked]) == [state or asked]
    assert bool(tools._states_for_gbd([asked])) is (state is not None)


def test_countries_are_read_only_where_a_place_goes() -> None:
    assert geo.countries_named("TB in Kenya", ["Kenya"])[0] == [("Kenya", "KEN")]
    assert geo.countries_named("TB in South Africa", ["South", "Africa"])[0] == [("South Africa", "ZAF")]
    assert geo.countries_named("Guinea worm cases", []) == ([], "Guinea worm cases")


def test_an_sql_answer_says_what_a_bound_is() -> None:
    ds = load_registry().get("ahead_ehe_jurisdictions")
    said = tools._bounds_read(ds, "SELECT county, count_lower_95 FROM ahead_ehe_jurisdictions")
    assert said == [
        "ahead_ehe_jurisdictions: count_lower_95 is: Lower 95% bound of estimated new infections."
    ]


def test_a_figure_printed_as_less_than_is_flagged_as_a_limit() -> None:
    text = load_registry().get("who_gho_hiv_incidence").contract.display_column("numeric_value")
    assert text is not None and text.name == "value_text"
    said = _cell_flag_sql("n", None, None, text)
    rows = duckdb.sql(
        f"SELECT {said} FROM (VALUES ('<0.01 [<0.01 - <0.1]'), ('0.46 [0.33 - 0.64]'), (NULL)) t(value_text)"
    ).fetchall()
    limit = "published as <0.01 [<0.01 - <0.1]: a figure with < or > is a limit, not an exact value"
    assert [r[0] for r in rows] == [limit, None, None]


def test_a_margin_the_publisher_doesnt_explain_is_shown_and_never_as_an_interval() -> None:
    margin = load_registry().get("mdhhs_sti_county").contract.margin_column("value")
    assert margin is not None and margin.name == "value_margin"
    said = _cell_flag_sql("n", None, None, margin=margin)
    rows = duckdb.sql(
        f"SELECT {said} FROM (VALUES (618.2, 10.7), (NULL, 10.7), (5, NULL)) t(n, value_margin)"
    )
    got = [r[0] for r in rows.fetchall()]
    assert "prints 10.7 beside this figure" in got[0] and "isn't an interval" in got[0]
    assert got[1:] == [None, None]


def test_a_change_in_a_fraction_is_never_called_percentage_points() -> None:
    assert published._points("fraction of all ED visits, as published").startswith("fraction")
    assert published._points("% of adults") == "percentage points"


def test_a_range_whose_level_the_publisher_doesnt_state_is_never_called_its_95_percent_interval() -> None:
    reg = load_registry()
    hiv, tb = reg.get("who_gho_hiv_incidence"), reg.get("who_gho_tb_incidence")
    assert "level isn't stated" in published.interval_note(hiv, hiv.semantic.series[0])
    assert published.interval_note(tb, tb.semantic.series[0]) == "the publisher's own 95% interval"


def test_a_note_for_a_figure_is_said_beside_it_with_any_flag() -> None:
    note = SimpleNamespace(name="figure_note", note_unless=None)
    flag = SimpleNamespace(name="flag")
    for given, want in (((None, None), ["fell"]), ((flag, None), ["*; fell"])):
        said = _cell_flag_sql("n", cast(Any, given[0]), None, None, None, cast(Any, note))
        rows = duckdb.sql(f"SELECT {said} FROM (VALUES (5, '*', 'fell')) t(n, flag, figure_note)").fetchall()
        assert [r[0] for r in rows] == want


def test_a_place_in_a_one_state_source_is_matched_with_or_without_the_state_and_by_its_other_names() -> None:
    col = load_registry().get("mdhhs_sti_county").contract.column("place")
    michigan, ohio = geo.place("Michigan"), geo.place("Ohio")
    named = replace(col, asked_as=(("Harbour HD", "Harbour health department"),))
    key = tools._place_key(named, michigan)
    assert key("Flint, Michigan") == key("Flint, MI") == key("flint") == "flint"
    assert key("Wayne County, Michigan") == key("Wayne County")
    assert key("Harbour HD") == key("harbour hd, MI") == key("Harbour health department")
    assert (
        key("Flint, Ohio") != key("Flint") and key("Michigan") == "Michigan"
    )  # another state's place never matches
    assert tools._place_key(named, ohio)("Flint, Michigan") != "flint"
    assert (
        tools._place_key(named)("Flint, Michigan") != "flint"
    )  # a source of many states needs the state said


def test_only_a_source_that_declares_one_state_drops_the_state_from_a_place() -> None:
    reg = load_registry()
    assert tools._only_state(reg.get("mdhhs_sti_county")) == geo.place("Michigan")
    assert tools._only_state(reg.get("cdc_hiv_surveillance_report")) is None


def test_note_for_names_another_column(tmp_path: Path) -> None:
    bad = CONTRACT.replace(
        "{property: sourceField, value: states}]",
        "{property: sourceField, value: states}, {property: noteFor, value: nothing}]",
    )
    write_registry(tmp_path, contract=bad)
    with pytest.raises(RegistryError, match="noteFor"):
        load_registry(tmp_path)
