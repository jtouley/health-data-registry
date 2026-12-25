"""Each get_aligned_with_gbd row says how it relates to GBD: comparable candidate, context only or unresolved (#902).

A keyed row is not a matched one. A 2025 count has no GBD 2023 estimate for its year, a species count is not GBD's
genus-wide figure, and GBD's pathogen lookup has no case-count measure: such a row keeps its observation and gets
no call, with the reasons on the row itself, so a copied row or a joined table can't present a background lookup
as its counterpart. Synthetic rows only (hard rule 5); no IHME call is made.
"""

from __future__ import annotations

import asyncio
import dataclasses
import re
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

import pytest
import yaml

from health_data_registry import tools
from health_data_registry.gbd_relation import REASONS, RowFacts, relate
from health_data_registry.query import Engine
from health_data_registry.registry import GbdCause, Registry, RegistryError, load_registry
from health_data_registry.server import build_server
from health_data_registry.store import build_snapshot, write_ndjson
from health_data_registry.tools import csv_records
from tests.conftest import CATALOG, CONTRACT, RECORDS, SEMANTIC, raw_fetch, write_registry
from tests.smoke.fixtures import CLINICAL, NNDSS, NNDSS_ROWS, NNDSS_URL, ROOT, nndss

CAURIS = "C. auris, clinical"
RELATION_COLUMNS = ["gbd_relationship", "gbd_reasons", "gbd_relationship_note"]


def _json(out: Any) -> dict[str, Any]:
    assert isinstance(out, dict), out
    return out


def _rows(out: dict[str, Any]) -> list[dict[str, Any]]:
    return [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]


# ------------------------------------------------------------------------------------------ the policy itself


def facts(**kw: Any) -> RowFacts:
    base: dict[str, Any] = {
        "condition": "Syphilis",
        "measure": "cases",
        "year": 2023,
        "mapped": True,
        "cause": "Syphilis",
        "scope": "same",
        "gbd_measure": "incidence",
        "pathogen_measures": tools.ETIOLOGY_MEASURES,
        "gbd_last_year": 2023,
    }
    return RowFacts(**(base | kw))


def test_a_same_scope_same_measure_in_period_row_is_a_comparable_candidate() -> None:
    r = relate(facts())
    assert (r.relationship, r.reasons) == ("comparable_candidate", ())
    assert r.note.startswith("Possible GBD counterpart") and "case definition" in r.note


@pytest.mark.parametrize(
    ("kw", "relationship", "reason", "words"),
    [
        ({"year": 2025}, "context_only", "year_outside_coverage", "GBD's estimates end in 2023, so GBD has no figure for 2025"),
        ({"pathogen": "Candida spp.", "scope": "broader", "condition": "C. auris (clinical cases)",
          "gbd_measure": "deaths"}, "context_only", "broader_pathogen_scope",
         "GBD's Candida spp. covers more than C. auris (clinical cases)"),
        ({"pathogen": "Legionella spp"}, "context_only", "measure_unsupported",
         "GBD's pathogen lookup gives only deaths, DALYs, YLDs, YLLs, not incidence, so no pathogen lookup fits this row"),
        ({"mapped": False}, "unresolved", "mapping_unknown", "no GBD cause is mapped to this condition in this registry yet"),
        ({"mapped": False, "no_cause": "GBD 2023 has no Lyme disease cause."}, "context_only", "no_gbd_cause",
         "GBD has no cause for this condition (GBD 2023 has no Lyme disease cause)"),
        ({"partial_area": "the Ohio sites only, not the whole state"}, "context_only", "partial_geography",
         "this row covers the Ohio sites only, not the whole state; GBD models the whole place"),
        ({"scope": None}, "unresolved", "scope_undeclared",
         "whether GBD's Syphilis uses the same case definition as these reported counts isn't confirmed yet"),
        ({"scope": None, "cause": "Lower respiratory infections", "pathogen": "Legionella spp", "gbd_measure": "deaths",
          "condition": "Legionellosis"}, "unresolved", "scope_undeclared",
         "whether GBD's Legionella spp counts the same infections as Legionellosis isn't confirmed yet"),
        ({"unkeyed_area": "the United States as a whole"}, "unresolved", "area_not_keyed",
         "this row is one figure for the United States as a whole, which isn't matched to a GBD location"),
        ({"gbd_measure": None, "measure": "rate"}, "unresolved", "measure_undeclared",
         "which GBD measure matches this rate figure isn't declared"),
        ({"gbd_measure": None, "no_gbd_measure": "GBD has no hospitalization measure."}, "context_only",
         "measure_no_gbd_counterpart", "no GBD measure counts what this cases figure counts"),
        ({"basis_unresolved": True}, "unresolved", "geography_basis_unresolved", "facility or by patient residence"),
        ({"located": False}, "unresolved", "location_unmatched", "this place has no GBD location name in this registry"),
    ],
)  # fmt: skip
def test_each_reason_has_its_relationship_and_a_plain_explanation(
    kw: dict[str, Any], relationship: str, reason: str, words: str
) -> None:
    r = relate(facts(**kw))
    assert reason in r.reasons and r.relationship == relationship
    assert words in r.note and r.note.endswith(".")
    assert "_" not in r.note  # plain words: never a reason code in the sentence a clinician reads


def test_a_known_mismatch_outranks_an_unknown_and_reasons_keep_one_order() -> None:
    r = relate(facts(year=2025, scope=None, pathogen="Candida spp.", gbd_measure="incidence"))
    assert r.relationship == "context_only"
    assert r.reasons == ("year_outside_coverage", "scope_undeclared", "measure_unsupported")
    assert r.codes == "year_outside_coverage;scope_undeclared;measure_unsupported"
    assert list(r.reasons) == [c for c in REASONS if c in r.reasons]


# ------------------------------------------------------------------------------------------ C. auris, real registry

# Michigan clinical C. auris in 2023 (inside GBD's years) and 2025 (after them), beside the smoke journey's rows.
EXTRA_ROWS = [
    nndss("MICHIGAN", CLINICAL, 2023, 52, m3="17"),
    nndss("Michigan", CLINICAL, 2025, 30, m1="1", m3="44"),
]


@pytest.fixture(scope="module")
def real(tmp_path_factory: pytest.TempPathFactory) -> tuple[Registry, Engine]:
    tmp = tmp_path_factory.mktemp("cauris")
    reg = load_registry(ROOT)
    lake = tmp / "lake"
    lake.mkdir()
    rows = [*NNDSS_ROWS, *EXTRA_ROWS]
    records = tmp / "nndss.ndjson"
    write_ndjson(records, rows)
    build_snapshot(lake, reg.get(NNDSS), [raw_fetch(NNDSS_URL, rows)], [records])
    return reg, Engine(registry=reg, lake=lake, hub=None, fetch_at_run_time=False)


def _cauris(real: tuple[Registry, Engine], y0: int, y1: int, fmt: str = "json") -> Any:
    reg, eng = real
    return tools.get_aligned_with_gbd(
        reg, eng, condition=CAURIS, locations=["Michigan"], year_start=y0, year_end=y1, fmt=fmt
    )


def test_a_2025_only_request_keeps_the_2025_count_and_presents_no_2023_result_as_its_counterpart(
    real: tuple[Registry, Engine],
) -> None:
    out = _json(_cauris(real, 2025, 2025))
    rows = _rows(out)
    assert rows and {r["year"] for r in rows} == {2025}
    observed = next(r for r in rows if r["observation_type"] == "year_end_ytd")
    assert observed["observed_value"] == 44  # the observation is kept (ADR 0018)
    assert observed["gbd_relationship"] == "context_only"
    assert set(observed["gbd_reasons"].split(";")) >= {
        "year_outside_coverage",
        "broader_pathogen_scope",
        "measure_unsupported",
    }
    assert "GBD has no figure for 2025" in observed["gbd_relationship_note"]
    # No call anywhere: not on the row, not as an answer-level suggestion, and never one in a silent default measure.
    assert all(r["suggested_gbd_call"] == "" for r in rows)
    assert "suggested_gbd_call" not in out
    assert not re.search(r"\byear=2023", str(out)) and "get_etiology(" not in str(out)


def test_a_mixed_year_request_keeps_each_year_with_its_own_relationship(
    real: tuple[Registry, Engine],
) -> None:
    rows = _rows(_json(_cauris(real, 2022, 2025)))
    by_year = {r["year"]: r for r in rows if r["observation_type"] == "year_end_ytd"}
    assert {2023, 2024, 2025} <= set(by_year)
    for y in (2024, 2025):
        assert "year_outside_coverage" in by_year[y]["gbd_reasons"].split(";"), y
    # Same year, genus vs species: still context, never a counterpart.
    same_year = by_year[2023]
    assert same_year["gbd_relationship"] == "context_only"
    assert "year_outside_coverage" not in same_year["gbd_reasons"]
    assert "broader_pathogen_scope" in same_year["gbd_reasons"].split(";")
    assert (
        "GBD's Candida spp. covers more than C. auris (clinical cases)" in same_year["gbd_relationship_note"]
    )
    assert all(r["suggested_gbd_call"] == "" for r in rows)


def test_the_csv_a_clinician_reads_shows_the_plain_note_and_no_codes(real: tuple[Registry, Engine]) -> None:
    """Doctors never see engineering labels: the CSV carries each row's plain note, and the relationship and reason
    codes stay in fmt="json" for client code (#913)."""
    text = _cauris(real, 2022, 2025, fmt="csv")
    table = text.split("\n\n", 1)[0]
    rows = csv_records(table)
    assert rows and all(
        r["gbd_relationship_note"].startswith("Background only, not this row's GBD counterpart") for r in rows
    )
    assert "gbd_relationship," not in table.splitlines()[0] and "gbd_reasons" not in table.splitlines()[0]
    for code in (
        "context_only",
        "comparable_candidate",
        "unresolved",
        "year_outside_coverage",
        "broader_pathogen_scope",
        "measure_unsupported",
        "gbd_context",
        "gbd_relationship_note says",
    ):
        assert code not in text, code
    assert "\n# GBD lookups: Background only, not a counterpart to the observed rows. " in text
    as_json = _json(_cauris(real, 2022, 2025))
    assert {"gbd_relationship", "gbd_reasons", "gbd_relationship_note"} <= set(as_json["columns"])
    assert as_json["gbd_context"]  # the key client code reads


def test_a_paged_answer_carries_the_relationship_on_every_page(
    real: tuple[Registry, Engine], monkeypatch: pytest.MonkeyPatch
) -> None:
    reg, eng = real
    monkeypatch.setenv("HDR_PAGE_CHARS", "2000")
    first = _json(
        tools.get_aligned_with_gbd(reg, eng, condition=CAURIS, locations=["Michigan"], year_start=2022,
                                   year_end=2025, fmt="json", page=1)
    )  # fmt: skip
    assert first["page"]["pages"] > 1
    pages = [first]
    for n in range(2, first["page"]["pages"] + 1):
        pages.append(
            _json(
                tools.get_aligned_with_gbd(reg, eng, condition=CAURIS, locations=["Michigan"], year_start=2022,
                                           year_end=2025, fmt="json", page=n, pin=first["page"]["pin"])
            )
        )  # fmt: skip
    for p in pages:
        assert all(c in p["columns"] for c in RELATION_COLUMNS)
        assert all(r["gbd_relationship"] == "context_only" for r in _rows(p))


# ------------------------------------------------------------------------------------------ toy registry

UNRELIABLE = '  - {property: unreliableRule, value: {kind: none, description: "None stated (toy)."}}\n'
# The contract declares that GBD's Syphilis cause counts the same infections as the toy syphilis series (gbdScope).
SAME_SCOPE = CONTRACT.replace(
    UNRELIABLE,
    UNRELIABLE
    + "  - property: gbdScope\n"
    + "    value:\n"
    + "      - {condition: syphilis, gbdCause: Syphilis, gbdPathogen: null, scope: same, reason: toy, "
    + "sources: [{document: toy}]}\n",
)


def _toy(tmp_path: Path, catalog: str = CATALOG, contract: str = SAME_SCOPE) -> tuple[Registry, Engine]:
    reg = load_registry(
        write_registry(tmp_path / "reg", catalog=catalog, contract=contract, semantic=SEMANTIC)
    )
    lake = tmp_path / "lake"
    lake.mkdir()
    f = tmp_path / "p.ndjson"
    write_ndjson(f, RECORDS)
    build_snapshot(
        lake, reg.get("toy_cases"), [raw_fetch("https://data.cdc.gov/resource/t.json", RECORDS)], [f]
    )
    return reg, Engine(registry=reg, lake=lake)


def test_a_valid_same_measure_mapping_still_generates_the_intended_call(tmp_path: Path) -> None:
    reg, eng = _toy(tmp_path)
    out = _json(tools.get_aligned_with_gbd(reg, eng, condition="syphilis", locations=["Michigan"], year_start=2023,
                                           year_end=2023, fmt="json"))  # fmt: skip
    (row,) = _rows(out)
    assert row["gbd_relationship"] == "comparable_candidate" and row["gbd_reasons"] == ""
    assert row["suggested_gbd_call"] == (
        "get_multi_location_trend(cause_name='Syphilis', locations=['Michigan'], start_year=2023, end_year=2023, "
        "measure='incidence', fmt='csv', language='en')"
    )


def test_an_undeclared_scope_is_unresolved_and_keeps_its_call(tmp_path: Path) -> None:
    reg, eng = _toy(tmp_path, contract=CONTRACT)
    (row,) = _rows(_json(tools.get_aligned_with_gbd(reg, eng, condition="syphilis", locations=["Michigan"],
                                                     fmt="json")))  # fmt: skip
    assert row["gbd_relationship"] == "unresolved" and row["gbd_reasons"] == "scope_undeclared"
    assert row["suggested_gbd_call"].startswith("get_multi_location_trend(cause_name='Syphilis'")


def test_a_pathogen_count_gets_no_etiology_call_in_a_silent_default_measure(tmp_path: Path) -> None:
    reg, eng = _toy(tmp_path)
    out = _json(tools.get_aligned_with_gbd(reg, eng, condition="legionellosis", locations=["Michigan"],
                                           fmt="json"))  # fmt: skip
    counts = [r for r in _rows(out) if r["measure"] == "cases"]
    assert counts and all("measure_unsupported" in r["gbd_reasons"].split(";") for r in counts)
    assert all(r["suggested_gbd_call"] == "" and r["gbd_relationship"] == "context_only" for r in counts)
    assert "get_etiology(" not in str(out)


def test_a_partial_catchment_is_context_only_with_its_area_named(tmp_path: Path) -> None:
    partial = CONTRACT.replace(
        "customProperties: [{property: role, value: dimension}, {property: sourceField, value: states}]",
        "customProperties:\n"
        "          - {property: role, value: dimension}\n"
        "          - {property: sourceField, value: states}\n"
        '          - {property: partialPlaces, value: {"OHIO": "the Ohio sites only, not the whole state"}}',
    )
    reg, eng = _toy(tmp_path, contract=partial)
    out = _json(
        tools.get_aligned_with_gbd(reg, eng, condition="legionellosis", locations=["Ohio"], fmt="json")
    )
    ohio = [r for r in _rows(out) if r["location_as_published"] == "Ohio"]
    assert ohio and all(r["gbd_relationship"] == "context_only" for r in ohio)
    assert all("partial_geography" in r["gbd_reasons"].split(";") for r in ohio)
    assert all("this row covers the Ohio sites only" in r["gbd_relationship_note"] for r in ohio)


def test_an_unmapped_condition_is_unresolved_on_the_row(tmp_path: Path) -> None:
    unmapped = CATALOG.replace("    - {condition: syphilis, cause: Syphilis}\n", "")
    reg, eng = _toy(tmp_path, catalog=unmapped, contract=CONTRACT)
    (row,) = _rows(_json(tools.get_aligned_with_gbd(reg, eng, condition="syphilis", locations=["Michigan"],
                                                     fmt="json")))  # fmt: skip
    assert (row["gbd_relationship"], row["gbd_reasons"]) == ("unresolved", "mapping_unknown")
    assert "no GBD cause is mapped to this condition in this registry yet" in row["gbd_relationship_note"]


def _syphilis_after_gbd(tmp_path: Path) -> dict[str, Any]:
    """Syphilis in Michigan asked for years after GBD's last one."""
    reg, eng = _toy(tmp_path)
    return _json(tools.get_aligned_with_gbd(reg, eng, condition="syphilis", locations=["Michigan"],
                                            year_start=2024, year_end=2025, fmt="json"))  # fmt: skip


def test_an_out_of_period_cause_lookup_goes_to_the_context_section_not_the_row(tmp_path: Path) -> None:
    out = _syphilis_after_gbd(tmp_path)
    assert out["rows"] == [] or all(r[-1] == "" for r in out["rows"])
    assert "suggested_gbd_call" not in out
    assert any("end_year=2023" in c and "not a counterpart" in c for c in out.get("gbd_context", []))


# ------------------------------------------------------------------------------------------ a clinician's journey


def test_a_clinician_asking_about_c_auris_in_michigan_is_not_handed_a_2023_genus_figure_as_a_match(
    real: tuple[Registry, Engine],
) -> None:
    """A clinician asks, through the MCP server, how Michigan's C. auris counts line up with GBD for 2022-2025.

    Every observed year is shown, each row says in plain words why GBD's figure is not its counterpart, and nothing
    in the answer invites reading GBD's interval as a test of the observed count.
    """
    reg, eng = real
    server = build_server(reg, eng)
    args = {"condition": CAURIS, "locations": ["Michigan"], "year_start": 2022, "year_end": 2025}
    out = asyncio.run(server.call_tool("get_aligned_with_gbd", args))
    content = getattr(out, "content", [])
    text = str(getattr(content[0], "text", "")) if content else ""
    table = csv_records(text.split("\n\n", 1)[0])
    years = {r["year"] for r in table}
    assert {"2023", "2024", "2025"} <= years
    assert "context_only" not in text  # the clinician reads the plain note, never the code
    for r in table:
        assert r["suggested_gbd_call"] == ""
        assert r["gbd_relationship_note"].startswith("Background only, not this row's GBD counterpart")
    assert "get_etiology(" not in text and not re.search(r"\byear=2023", text)
    assert "GBD's interval is not a test of observed surveillance data" in text


# ------------------------------------------------------------------------------------------ fix round (#913)

LATER_SYPHILIS = [
    *RECORDS,
    {"states": "MICHIGAN", "year": "2024", "label": "Syphilis", "m1": "1100", "m2": "11.0"},
]


def test_a_later_year_with_an_undeclared_scope_keeps_a_background_lookup(tmp_path: Path) -> None:
    """A mixed-year request: the 2023 row keeps its call (unresolved), and the 2024 row, with no GBD year, has its
    lookup listed once in gbd_context rather than lost (#913, data review finding 1)."""
    reg = load_registry(
        write_registry(tmp_path / "reg", catalog=CATALOG, contract=CONTRACT, semantic=SEMANTIC)
    )
    lake = tmp_path / "lake"
    lake.mkdir()
    f = tmp_path / "p.ndjson"
    write_ndjson(f, LATER_SYPHILIS)
    build_snapshot(
        lake, reg.get("toy_cases"), [raw_fetch("https://data.cdc.gov/resource/t.json", LATER_SYPHILIS)], [f]
    )
    eng = Engine(registry=reg, lake=lake)
    out = _json(tools.get_aligned_with_gbd(reg, eng, condition="syphilis", locations=["Michigan"], year_start=2022,
                                           year_end=2025, fmt="json"))  # fmt: skip
    by_year = {r["year"]: r for r in _rows(out)}
    assert by_year[2023]["gbd_relationship"] == "unresolved" and by_year[2023]["suggested_gbd_call"]
    later = by_year[2024]
    assert (
        later["gbd_reasons"] == "year_outside_coverage;scope_undeclared" and later["suggested_gbd_call"] == ""
    )
    (context,) = out["gbd_context"]
    assert context.startswith("Background only, not a counterpart to Syphilis 2024 (toy_cases). ")
    assert "GBD has no figure for 2024" in context and context.endswith(by_year[2023]["suggested_gbd_call"])


NATION_SEMANTIC = (
    SEMANTIC
    + """\
  - condition: syphilis
    label: Syphilis (whole country)
    metric: case_count
    measure: cases
    filters: {condition: Syphilis}
    place_coverage: the United States as a whole
    time_dimension: year
"""
)


def test_a_whole_country_figure_is_not_called_part_of_a_place(tmp_path: Path) -> None:
    reg = load_registry(
        write_registry(tmp_path / "reg", catalog=CATALOG, contract=CONTRACT, semantic=NATION_SEMANTIC)
    )
    lake = tmp_path / "lake"
    lake.mkdir()
    f = tmp_path / "p.ndjson"
    write_ndjson(f, RECORDS)
    build_snapshot(
        lake, reg.get("toy_cases"), [raw_fetch("https://data.cdc.gov/resource/t.json", RECORDS)], [f]
    )
    out = _json(
        tools.get_aligned_with_gbd(reg, Engine(registry=reg, lake=lake), condition="syphilis", fmt="json")
    )
    nation = [r for r in _rows(out) if r["condition"] == "Syphilis (whole country)"]
    assert nation and all("partial_geography" not in r["gbd_reasons"] for r in nation)
    assert all(
        "area_not_keyed" in r["gbd_reasons"].split(";") and r["gbd_relationship"] == "unresolved"
        for r in nation
    )
    assert all("one figure for the United States as a whole" in r["gbd_relationship_note"] for r in nation)


def test_only_an_unresolved_row_whose_cause_measure_and_place_are_known_carries_a_call(
    tmp_path: Path,
) -> None:
    """docs/tools.md: an unresolved row carries a call only where the cause, measure and place are known."""
    reg, eng = _toy(tmp_path, contract=CONTRACT)
    rows = _rows(_json(tools.get_aligned_with_gbd(reg, eng, condition="legionellosis", locations=["Michigan"],
                                                   fmt="json")))  # fmt: skip
    rates = [r for r in rows if r["measure"] == "rate" and r["year"] <= tools.GBD_LAST_YEAR]
    assert rates and all(r["gbd_relationship"] == "unresolved" for r in rates)
    assert all(
        "measure_undeclared" in r["gbd_reasons"].split(";") and r["suggested_gbd_call"] == "" for r in rates
    )


def test_the_contract_declares_the_scope_and_validate_keeps_it_matched_to_the_catalog(tmp_path: Path) -> None:
    """The scope comes from the contract, the semantic layer's source (#913). A declaration about a condition the
    catalog doesn't map, or to another GBD cause, fails to load, so the two can never disagree."""
    assert load_registry(write_registry(tmp_path / "ok", contract=SAME_SCOPE)).get(
        "toy_cases"
    ).contract.gbd_scope == {"syphilis": "same"}
    other_cause = SAME_SCOPE.replace("gbdCause: Syphilis", "gbdCause: Gonococcal infection")
    with pytest.raises(
        RegistryError, match="gbdScope declares 'syphilis' against GBD 'Gonococcal infection'"
    ):
        load_registry(write_registry(tmp_path / "cause", contract=other_cause))
    unmapped = CATALOG.replace("    - {condition: syphilis, cause: Syphilis}\n", "")
    with pytest.raises(RegistryError, match="has no such condition"):
        load_registry(write_registry(tmp_path / "gone", catalog=unmapped, contract=SAME_SCOPE))
    with pytest.raises(RegistryError, match="use one of same, broader, narrower"):
        load_registry(
            write_registry(tmp_path / "word", contract=SAME_SCOPE.replace("scope: same", "scope: wider"))
        )


def test_the_real_c_auris_contracts_declare_gbd_candida_broader_with_sources() -> None:
    reg = load_registry(ROOT)
    for ds_id, conds in (
        ("cdc_nndss_weekly", ["Candida auris, clinical", "Candida auris, screening"]),
        ("cdc_arln_cauris", ["Candida auris"]),
        ("cdc_nndss_annual_tables", ["Candida auris, Clinical\u2020", "Candida auris, Screening\u2021"]),
    ):
        contract = reg.get(ds_id).contract
        assert {c: contract.gbd_scope.get(c) for c in conds} == dict.fromkeys(conds, "broader"), ds_id
        assert "Candidozyma auris" in str(contract.raw["description"]["limitations"]), ds_id


# ------------------------------------------------------------------------------------------ second /code-review (#913)


def test_a_year_read_as_text_is_still_checked_against_gbds_years(
    real: tuple[Registry, Engine], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read that returns the year as text (or Decimal, or a numpy integer) is still checked: a 2025 row is never
    given GBD 2023's lookup as its counterpart."""
    original = tools.series_rows

    def as_text(*a: Any, **kw: Any) -> Any:
        got, unmatched, method = original(*a, **kw)
        return [r._replace(year=str(r.year)) for r in got], unmatched, method

    monkeypatch.setattr(tools, "series_rows", as_text)
    rows = _rows(_json(_cauris(real, 2025, 2025)))
    assert rows and all("year_outside_coverage" in r["gbd_reasons"].split(";") for r in rows)
    assert all(r["gbd_relationship"] == "context_only" and r["suggested_gbd_call"] == "" for r in rows)


ONLY_2024 = [
    {"states": "MICHIGAN", "year": "2024", "label": "Syphilis", "m1": "1100", "m2": "11.0"},
    {"states": "MICHIGAN", "year": "2024", "label": "Legionellosis", "m1": "N", "m2": ""},
]


def test_with_no_years_asked_a_lookup_for_rows_all_after_gbds_years_is_background(tmp_path: Path) -> None:
    """No years asked, and every observed row is after 2023: the answer-level GBD lookup is background, and it is
    listed even when a row has already put one there (a mixed answer keeps the fallback)."""
    reg = load_registry(
        write_registry(tmp_path / "reg", catalog=CATALOG, contract=CONTRACT, semantic=NATION_SEMANTIC)
    )
    lake = tmp_path / "lake"
    lake.mkdir()
    f = tmp_path / "p.ndjson"
    write_ndjson(f, ONLY_2024)
    build_snapshot(
        lake, reg.get("toy_cases"), [raw_fetch("https://data.cdc.gov/resource/t.json", ONLY_2024)], [f]
    )
    out = _json(
        tools.get_aligned_with_gbd(reg, Engine(registry=reg, lake=lake), condition="syphilis", fmt="json")
    )
    assert out["rows"] and all(r[-1] == "" for r in out["rows"])
    assert "suggested_gbd_call" not in out
    context = " ".join(out["gbd_context"])
    assert "Syphilis 2024 (toy_cases)" in context  # the keyed state row's own lookup
    assert "the observed rows" in context and "GBD's estimates end in 2023, before the years asked" in context


def test_a_gbdscope_change_is_classed_metadata_and_needs_only_a_patch_bump() -> None:
    """The maintainer's decision of 20 Dec 2026 (#950): gbdScope is read only at answer time and changes no number,
    so adding it, or changing its scope, reason or sources, is a metadata change."""
    import json

    from health_data_registry.contract_changes import classify, load_config, problems

    config = load_config(ROOT)
    doc = yaml.safe_load((ROOT / "contracts" / "cdc_nndss_weekly.odcs.yaml").read_text(encoding="utf-8"))
    without = json.loads(json.dumps(doc))
    without["customProperties"] = [p for p in without["customProperties"] if p["property"] != "gbdScope"]
    flipped = json.loads(json.dumps(doc))
    (scope,) = [p for p in flipped["customProperties"] if p["property"] == "gbdScope"]
    scope["value"][0]["scope"] = "same"
    for old, new in ((without, doc), (doc, flipped)):
        change = classify(old, {**new, "version": "9.9.10"}, config)
        assert change.classes == {"metadata"}
    assert not problems(classify({**doc, "version": "9.9.9"}, {**flipped, "version": "9.9.10"}, config), config,
                        decided_to_new=False)  # fmt: skip


# ------------------------------------------------------------------------ matches nobody has reviewed yet (#441)

TREAT = "been reviewed yet, so treat any comparison with GBD as unconfirmed."
LEGIONELLA = "Legionella spp (within Lower respiratory infections)"


def _unreviewed(name: str) -> str:
    return f"The registry's match to GBD's {name} hasn't {TREAT}"


# Made-up review dates on the toy catalog: only the maintainer's review sets this field on a real one.
ALL_REVIEWED = CATALOG.replace("pathogen: Legionella spp}", "pathogen: Legionella spp, reviewed: 2026-12-01}")
ALL_REVIEWED = ALL_REVIEWED.replace("cause: Syphilis}", "cause: Syphilis, reviewed: 2026-12-01}")


def _said(value: Any) -> int:
    return str(value).count("reviewed yet")


@pytest.mark.parametrize("condition", ["syphilis", "legionellosis"])
def test_an_unreviewed_match_is_said_once_and_changes_nothing_else(condition: str, tmp_path: Path) -> None:
    ask = {"condition": condition, "locations": ["Michigan"], "year_start": 2023, "year_end": 2023}
    (reg, eng), (done, done_eng) = (
        _toy(tmp_path / name, catalog=catalog)
        for name, catalog in (("open", CATALOG), ("reviewed", ALL_REVIEWED))
    )
    out = _json(tools.get_aligned_with_gbd(reg, eng, fmt="json", **ask))
    reviewed = _json(tools.get_aligned_with_gbd(done, done_eng, fmt="json", **ask))
    note = _unreviewed("Syphilis" if condition == "syphilis" else LEGIONELLA)
    assert out["notes"].count(note) == 1 and _said(out) == 1
    assert _said(reviewed) == 0
    assert [n for n in out["notes"] if n != note] == reviewed["notes"]
    assert {k: v for k, v in out.items() if k != "notes"} == {
        k: v for k, v in reviewed.items() if k != "notes"
    }


def test_a_background_lookup_from_an_unreviewed_match_says_so_once(tmp_path: Path) -> None:
    out = _syphilis_after_gbd(tmp_path)
    assert out["gbd_context"] and out["notes"].count(_unreviewed("Syphilis")) == 1


def test_a_hand_off_built_from_a_catalog_match_says_so_and_the_words_alone_do_not(tmp_path: Path) -> None:
    reg, _ = _toy(tmp_path / "open")
    done, _ = _toy(tmp_path / "reviewed", catalog=ALL_REVIEWED)
    asks: list[Callable[[Registry], Any]] = [
        lambda r: tools.gbd_burden_calls(
            r, "syphilis", ["Michigan"], 2023, "dalys"
        ),  # the crosswalk's condition
        lambda r: tools.gbd_burden_calls(
            r, "lower respiratory infections", [], 2023, "dalys"
        ),  # a cause's name
        lambda r: tools.unknown_condition(r, "lower respiratory infections burden", "json"),
        lambda r: tools.gbd_handoff(r, "syphilis DALYs", ["Michigan"], 2023, "dalys", "json"),
        lambda r: tools.suggest_datasets(r, "syphilis by county", fmt="json"),  # nothing here fits
        lambda r: tools.search_datasets(r, topic="syphilis", geography="county", fmt="json"),
    ]
    for ask in asks:
        out, reviewed = ask(reg), ask(done)
        assert _said(out) == 1 and any(
            f"(Note: {_unreviewed(x)})" in str(out).replace("\\'", "'")
            for x in ("Syphilis", "Lower respiratory infections")
        )
        assert _said(reviewed) == 0 and "cause_name=" in str(reviewed)
    # No catalog match: the call passes the clinician's own words.
    words = tools.gbd_burden_calls(reg, "scrub typhus", [], 2023, "dalys")
    assert "cause_name='scrub typhus'" in words[0] and _said(words) == 0


def test_several_unreviewed_matches_are_one_sentence_that_names_each() -> None:
    hep_a, hep_b = (GbdCause(condition=c, cause=c) for c in ("Acute hepatitis A", "Acute hepatitis B"))
    assert tools.gbd_review_notes([hep_b, hep_a, hep_b]) == [
        f"The registry's matches to GBD's Acute hepatitis A and Acute hepatitis B haven't {TREAT}"
    ]
    checked = hep_a.model_copy(update={"reviewed": date(2026, 12, 1)})
    assert tools.gbd_review_notes([checked, hep_b]) == [_unreviewed("Acute hepatitis B")]
    assert tools.gbd_review_notes([checked]) == [] == tools.gbd_review_notes([])


def test_a_reviewed_match_is_not_doubted_for_another_condition_under_its_cause(tmp_path: Path) -> None:
    """Congenital syphilis, reviewed, shares GBD's Syphilis with conditions nobody has reviewed."""
    shared = ALL_REVIEWED.replace(
        "cause: Lower respiratory infections, pathogen: Legionella spp, reviewed: 2026-12-01}",
        "cause: Syphilis}",
    )
    reg, _ = _toy(tmp_path, catalog=shared)
    assert _said(tools.gbd_burden_calls(reg, "syphilis", [], 2023, "dalys")) == 0
    assert _said(tools.gbd_burden_calls(reg, "legionellosis", [], 2023, "dalys")) == 1


def test_the_sentence_goes_on_the_unreviewed_pathogens_own_call(tmp_path: Path) -> None:
    reg, _ = _toy(tmp_path, catalog=ALL_REVIEWED)
    causes = reg.get("toy_cases").entry.gbd.causes
    lri = "Lower respiratory infections"
    causes[:] = [causes[0], GbdCause(condition="syphilis", cause=lri, pathogen="Influenza")]  # made up
    legionella, influenza = tools.gbd_burden_calls(reg, "legionellosis and syphilis", [], 2023, "deaths")
    assert "Legionella spp" in legionella and _said(legionella) == 0
    assert _unreviewed("Influenza (within Lower respiratory infections)") in influenza


@pytest.mark.parametrize("reviewed_first", [True, False])
def test_one_sources_review_does_not_stand_for_anothers_match(reviewed_first: bool, tmp_path: Path) -> None:
    """A call built from a cause's name doesn't say whose match it rests on, so one unreviewed match is enough."""
    reg, _ = _toy(tmp_path / "open")
    done, _ = _toy(tmp_path / "reviewed", catalog=ALL_REVIEWED)
    ds, checked = reg.get("toy_cases"), done.get("toy_cases")
    two = {"a": checked, "b": ds} if reviewed_first else {"a": ds, "b": checked}
    both = dataclasses.replace(reg, datasets=two)
    assert _said(tools.gbd_burden_calls(both, "lower respiratory infections", [], 2023, "dalys")) == 1
