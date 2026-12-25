"""Exact outputs of the catalog, rate and provenance tools on the synthetic registry (they kill mutants).

Clinicians read these strings; a change to one should be a reviewed change here.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import tools
from health_data_registry.query import Engine
from health_data_registry.registry import DRAFT_NOTE, Registry, load_registry
from health_data_registry.server import build_server
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import CONTRACT, RECORDS, SEMANTIC, raw_fetch, write_registry

POP_CONTRACT = CONTRACT.replace(
    "      - name: rate_per_100k\n",
    "      - name: population\n"
    "        physicalType: BIGINT\n"
    "        logicalType: integer\n"
    "        description: Census resident population.\n"
    "        customProperties: [{property: role, value: measure}, {property: sourceField, value: pop}]\n"
    "      - name: rate_per_100k\n",
)
POP_SEMANTIC = SEMANTIC.replace(
    "  - {name: rate, column: rate_per_100k,",
    "  - {name: residents, column: population, kind: count, unit: '1', description: residents}\n"
    "  - {name: rate, column: rate_per_100k,",
).replace(
    "  - {name: case_rate,",
    "  - {name: pop_total, description: Residents, measure: residents, aggregation: sum}\n  - {name: case_rate,",
) + (
    "  - {condition: population, label: Population, metric: pop_total, measure: population,"
    " filters: {condition: Legionellosis}, location_dimension: state, time_dimension: year}\n"
)
POP_RECORDS = [{**r, "pop": {"MICHIGAN": "10000000", "OHIO": "0"}.get(r["states"])} for r in RECORDS]


@pytest.fixture
def pop(tmp_path: Path) -> tuple[Registry, Engine]:
    reg = load_registry(write_registry(tmp_path / "reg", contract=POP_CONTRACT, semantic=POP_SEMANTIC))
    lake = tmp_path / "lake"
    lake.mkdir()
    f = tmp_path / "p.ndjson"
    write_ndjson(f, POP_RECORDS)
    build_snapshot(
        lake, reg.get("toy_cases"), [raw_fetch("https://data.cdc.gov/resource/p.json", POP_RECORDS)], [f]
    )
    return reg, Engine(registry=reg, lake=lake)


def _json(out: Any) -> dict[str, Any]:
    assert isinstance(out, dict)
    return out


def test_get_rate_is_crude_and_says_so(pop: tuple[Registry, Engine]) -> None:
    reg, eng = pop
    out = _json(tools.get_rate(reg, eng, condition="legionellosis", locations=["Michigan", "Ohio"], year=2023,
                               fmt="json"))  # fmt: skip
    assert out["columns"] == ["location", "year", "condition", "measure", "cases", "population", "rate_per_100k",
                              "lower_95", "upper_95", "period_status", "flags", "case_source", "population_source",
                              "observation_type", "computed"]  # fmt: skip
    label = ("computed here: crude rate per 100,000 = count / Census July 1 population x 100,000, with an exact "
             "Poisson (Garwood) 95% interval; count and population as published")  # fmt: skip
    assert out["rows"] == [
        ["Michigan", 2023, "Legionellosis", "cases", 310, 10000000, 3.1, 2.764, 3.465, "", "", "toy_cases",
         "toy_cases", "as_published", label],
        # A zero population is no denominator: no rate, and it says why.
        ["Ohio", 2023, "Legionellosis", "cases", 400, 0, None, None, None, "",
         "the Census population for Ohio in 2023 is 0, so no rate", "toy_cases", "toy_cases", "as_published",
         label],
    ]  # fmt: skip
    assert out["notes"][0] == (
        "Method: crude rate = count / Census July 1 population x 100,000, with the exact Poisson (Garwood) 95% "
        "interval for the count divided by the population. The count is in the cases column; the measure column "
        "says whether it counts cases, deaths or hospitalized patients."
    )
    assert "not age-standardised" in out["notes"][1]
    empty = _json(
        tools.get_rate(reg, eng, condition="legionellosis", locations=["Michigan"], year=2024, fmt="json")
    )
    assert [r[:7] + r[10:13] for r in empty["rows"]] == [
        ["Michigan", 2024, "Legionellosis", "cases", None, 10000000, None,
         "1 value in this count suppressed or missing in the source, and none of them has a number, so no count and "
         "no rate (it is not zero)",
         "toy_cases", "toy_cases"]
    ]  # fmt: skip
    csv = tools.get_rate(reg, eng, condition="legionellosis", locations=["Michigan"], year=2023)
    assert isinstance(csv, str) and csv.startswith("Place,Year,Condition,Measure,Cases,Population,")
    assert tools.get_rate(reg, eng, condition="mumps", year=2023, fmt="json") == {
        "message": "No loaded source reports 'mumps' as counts of cases, deaths or hospitalized patients.",
        "refused": "unknown_condition",
        "next_step": "Open describe_dataset for a source search_datasets lists, pick one of its condition labels, "
        "and ask again with that label.",
    }


def test_get_rate_without_population(registry: Registry, lake: Path) -> None:
    out = tools.get_rate(
        registry, Engine(registry=registry, lake=lake), condition="syphilis", year=2023, fmt="json"
    )
    assert out == {
        "message": "Population counts (Census) aren't loaded yet, so a rate can't be worked out here. Use "
        "get_series for the counts, or a published rate if the source has one (describe_dataset says).",
        "refused": "no_denominator",
        "next_step": "Use get_series for the counts, or a rate the source publishes (describe_dataset says).",
    }


def test_get_rate_refusal_is_plain(pop: tuple[Registry, Engine], tmp_path: Path) -> None:
    reg, _ = pop
    out = _json(tools.get_rate(reg, Engine(registry=reg, lake=tmp_path / "none"), condition="legionellosis",
                               year=2023, fmt="json"))  # fmt: skip
    assert out["refused"] == "no_snapshot" and "has reading data turned off" in out["message"]


def _snapshot_id(lake: Path) -> str:
    """The toy snapshot's id: it hashes the method digest (ADR 0016) as well as the raw bytes and versions."""
    from health_data_registry.store import latest_snapshot

    found = latest_snapshot(lake, "toy_cases")
    assert found is not None
    return found[1].snapshot_id


def test_list_sources_exact(registry: Registry, lake: Path) -> None:
    eng = Engine(registry=registry, lake=lake)
    out = _json(tools.list_sources(registry, eng, fmt="json"))
    assert out == {
        "columns": ["source_id", "title", "agency", "years", "geography", "updated", "retrieved_at", "review",
                    "automated_checks", "source_url", "data_from", "audit_raw_sha256", "audit_snapshot_id",
                    "audit_contract_version"],
        "rows": [["toy_cases", "Toy notifiable condition cases by state and year", "CDC", "2022-2024",
                  "nation state", "weekly", "2026-11-24T12:00:00", "draft", "passed",
                  "https://data.cdc.gov/d/toy0-toy0", "the local lake (a maintainer's copy)",
                  "227232863363b7f6d297ffab7de67fbf91f8890d5c439fd8f6baa52464a41c9d",
                  _snapshot_id(lake), "0.1.0"]],
        "notes": ["Reviewed (review in JSON) = draft means the project's maintainer hasn't yet checked how this source's figures are "
                  "read from the publisher's files.",
                  "Automated test questions (automated_checks in JSON) says whether the source has passed the registry's automated test questions for "
                  "how its figures are read: 'passed', 'not passed yet', or 'not passed yet (served from the copy "
                  "published on <date>)'. Whether it passed never decides whether its figures are given.",
                  "Licence of every source listed: public-domain-us-federal.",
                  "One row per source. get_provenance gives each of a source's files with its sha256, and how to "
                  "cite it; describe_dataset its conditions, columns and caveats."],
    }  # fmt: skip
    assert _json(tools.list_sources(registry, None, fmt="json"))["rows"][0][6] == ""
    assert _json(tools.list_sources(registry, eng, condition="syphilis", fmt="json"))["rows"]
    none = _json(tools.list_sources(registry, eng, condition="mumps", fmt="json"))
    assert none["rows"] == [] and none["notes"] == [
        "No source matches. What to do next: Try again without a condition or geography, or open describe_dataset "
        "for a source search_datasets lists, pick one of its condition labels, and ask again with that label.",
        tools.NO_DATA_HERE,
    ]
    assert _json(tools.list_sources(registry, eng, geography_level="county", fmt="json"))["rows"] == []
    assert _json(tools.list_sources(registry, eng, geography_level="state", fmt="json"))["rows"]


def test_search_datasets_exact(registry: Registry) -> None:
    out = _json(tools.search_datasets(registry, topic="legionella legionellosis in states", fmt="json"))
    assert out == {
        "columns": ["source_id", "title", "agency", "years", "geography", "why_it_fits", *tools.PROVENANCE_COLUMNS],
        "rows": [["toy_cases", "Toy notifiable condition cases by state and year", "CDC", "2022-2024",
                  "nation state", "mentions legionella, legionellosis; One row per reporting area, condition and year.",
                  "CDC, Toy notifiable condition cases by state and year", "https://data.cdc.gov/d/toy0-toy0",
                  "not fetched yet", "Centers for Disease Control and Prevention. (n.d.). *Toy notifiable condition cases by state and year* [Data set]. U.S. Department of Health and Human Services. https://data.cdc.gov/d/toy0-toy0",
                  "public-domain-us-federal (https://www.cdc.gov/other/agencymaterials.html)", "draft",
                  "not fetched yet", "not fetched yet", "0.1.0"]],
        "notes": ["Next: describe_dataset with a source_id to see what it can and can't answer."],
    }  # fmt: skip
    plain = _json(tools.search_datasets(registry, fmt="json"))
    assert plain["rows"][0][5] == "One row per reporting area, condition and year."
    for kw in ({"id_area": "oncology"}, {"geography": "county"}, {"year_start": 2025}, {"year_end": 2021},
               {"topic": "mumps"}):  # fmt: skip
        miss = _json(tools.search_datasets(registry, fmt="json", **kw))
        assert miss["refused"] == "no_dataset_matched" and miss["next_step"] == (
            "Try a broader topic, or suggest_datasets with your whole question. If no tool here finds a source for "
            "this topic, tell the doctor this registry has no data for it, name the publisher that collects this "
            "data if you know it (saying the name comes from general knowledge, not from this registry), and don't "
            "present figures from news reports or memory as surveillance data."
        )
    for kw in (
        {"id_area": "infectious_disease"},
        {"geography": "state"},
        {"year_start": 2024},
        {"year_end": 2022},
    ):
        assert _json(tools.search_datasets(registry, fmt="json", **kw))["rows"]


def test_suggest_datasets_exact(registry: Registry) -> None:
    out = _json(
        tools.suggest_datasets(registry, "Legionellosis in Michigan counties 2019 to 2021?", fmt="json")
    )
    assert out == {
        "columns": ["source_id", "can_answer", "why", "what_it_supports", "role", *tools.PROVENANCE_COLUMNS],
        "rows": [["toy_cases", "no", "goes down to nation, state only, not county; covers 2022-2024 only",
                  "Legionellosis (cases); Legionellosis (rate); Syphilis (cases)", "none",
                  "CDC, Toy notifiable condition cases by state and year",
                  "https://data.cdc.gov/d/toy0-toy0", "not fetched yet",
                  "Centers for Disease Control and Prevention. (n.d.). *Toy notifiable condition cases by state and "
                  "year* [Data set]. U.S. Department of Health and Human Services. https://data.cdc.gov/d/toy0-toy0",
                  "public-domain-us-federal (https://www.cdc.gov/other/agencymaterials.html)", "draft",
                  "not fetched yet", "not fetched yet", "0.1.0"]],
        "notes": [
            "Read as: condition words legionellosis, places Michigan, years 2019 to 2021.",
            # #904: plain sentences, the best answer first; the gaps, never a zero; no "no data here" for a
            # condition the registry lists.
            "CDC Toy notifiable condition cases by state and year tracks Legionellosis, but not quite as you asked:",
            "No public source here breaks Legionellosis down by county.",
            "CDC Toy notifiable condition cases by state and year covers 2022 to 2024, so there is no figure for "
            "the other years you asked about, which isn't the same as zero cases.",
            "Public data shows what and where; your hospital's own data, kept in approved systems, answers why.",
            "Never put patient information in the chat.",
        ],
        "presentation_rules": tools.PRESENTATION_RULES,
        "outside_registry": [
            "For modelled burden of Lower respiratory infections (Legionella spp), ask the IHME GBD connector: "
            "get_etiology(pathogen_name='Legionella spp', cause_name='Lower respiratory infections', "
            "locations=['Michigan'], year=2021, fmt='csv', language='en') (GBD has no incidence by pathogen, so this returns another measure, not incidence) "
            "(Note: The registry's match to GBD's Legionella spp (within Lower respiratory infections) hasn't been "
            "reviewed yet, so treat any comparison with GBD as unconfirmed.)"
        ],
        "feasibility": [
            {"part": "condition", "status": "listed",
             "detail": "toy_cases lists it; the parts below say what keeps it from answering"},
            {"part": "place: Michigan", "status": "unknown",
             "detail": "toy_cases doesn't declare whether Michigan is covered; get_series for Michigan says whether "
                       "there are rows for it"},
            {"part": "level: county", "status": "no_match",
             "detail": "no source here reports legionellosis by county"},
            {"part": "years", "status": "no_match",
             "detail": "toy_cases covers 2022 to 2024, so nothing for 2019 to 2021: no figure here, which is not "
                       "zero cases"},
        ],
    }  # fmt: skip
    ok = _json(tools.suggest_datasets(registry, "syphilis in Ohio 2023", fmt="json"))
    assert ok["rows"][0][:3] == [
        "toy_cases",
        "unknown",  # its catalog's level never declares places (#111)
        "this source doesn't declare which places it covers yet, so it isn't known whether it covers Ohio",
    ]
    off = _json(tools.suggest_datasets(registry, "measles", fmt="json"))
    assert off["rows"][0][1:3] == ["no", "doesn't cover this condition"]


def test_describe_dataset_text(registry: Registry, lake: Path) -> None:
    text = str(tools.describe_dataset(registry, "toy_cases", Engine(registry=registry, lake=lake)))
    for line in [
        "Toy notifiable condition cases by state and year (toy_cases)",
        "Publisher: Centers for Disease Control and Prevention",
        "One row is: One row per reporting area, condition and year.",
        "Years: 2022-2024. Places: nation, state. Last fetched: 2026-11-24.",
        "- condition='legionellosis': Legionellosis (cases, case status confirmed and probable, case definition: "
        "CSTE 2005 (09-ID-04)); Legionellosis (rate)",
        "- condition='syphilis': Syphilis (cases)",
        "- cases: Confirmed and probable cases reported that year.",
        "Total rows: reporting_area = 'US RESIDENTS'",
        "Counts and rates: cases: count (added up); rate: rate (never added up)",
        "- Counts for the latest year are provisional.",
        "- Is 'N' a true zero or not notifiable?",
        "Name the source in your answer as: CDC, Toy notifiable condition cases by state and year (toy_cases)",
        "Licence: public-domain-us-federal (https://www.cdc.gov/other/agencymaterials.html)",
        "Review status: draft",
    ]:
        assert line in text.splitlines(), line
    info = _json(tools.describe_dataset(registry, "toy_cases", fmt="json"))
    assert info["columns"][3] == {"name": "cases", "means": "Confirmed and probable cases reported that year.",
                                  "unit": None, "missing_codes": ["-", "N"], "flag_codes": {},
                                  "partial_places": {}, "renamed_labels": {}}  # fmt: skip
    assert info["last_fetched"] == "" and info["running_totals"] == []
    assert info["total_rows"] == "reporting_area = 'US RESIDENTS'"


def test_provenance_and_caveats_exact(registry: Registry, lake: Path) -> None:
    eng = Engine(registry=registry, lake=lake)
    out = _json(tools.get_provenance(registry, eng, source_id="toy_cases", year=2023, fmt="json"))
    m = eng.manifest("toy_cases")
    assert out["columns"] == [
        "source_id",
        "url",
        "retrieved_at",
        "audit_content_sha256",
        "audit_snapshot_id",
        "audit_contract_version",
    ]
    assert out["rows"] == [["toy_cases", "https://data.cdc.gov/resource/toy0-toy0.json", m.retrieved_at,
                            m.raw_sha256[0], m.snapshot_id, "0.1.0"]]  # fmt: skip
    assert out["notes"][:-4] == [
        "Every row for 2023 in this source comes from the fetches listed.",
        "Case definitions: Legionellosis: CSTE 2005 (09-ID-04)",
        "The whole loaded copy these fetches made, every year in it, holds: 6 rows; year: 2022 to 2024 (3 distinct "
        "values).",
        "Each content hash identifies the exact bytes fetched; the same hash means the same data. Hashes, snapshot "
        "ids and contract versions are kept for the record and the registry's provenance log, not for a reply.",
        "Data from: the local lake (a maintainer's copy). Contract toy_cases version 0.1.0.",
    ]
    assert out["notes"][-4].startswith("Add it to a Claude project: ")
    # Like every paged answer, it ends with the source's name, citation and audit record (tools.provenance_notes).
    assert out["notes"][-3:] == tools.provenance_notes(registry.get("toy_cases"), m)
    assert out["notes"][-2] == (
        "Citation, give only when asked for sources or a citation: Centers for Disease Control and Prevention. "
        "(n.d.). *Toy notifiable condition cases by state and year* [Data set]. U.S. Department of Health and Human "
        "Services. Retrieved November 24, 2026, from https://data.cdc.gov/d/toy0-toy0"
    )
    assert len(_json(tools.get_provenance(registry, eng, source_id="toy_cases", fmt="json"))["notes"]) == 8
    cav = _json(tools.list_caveats(registry, source_id="toy_cases", fmt="json"))
    assert cav["columns"] == ["source_id", "kind", "caveat"]
    assert cav["rows"][:5] == [
        ["toy_cases", "caveat", "Counts for the latest year are provisional."],
        ["toy_cases", "not yet confirmed", "Is 'N' a true zero or not notifiable?"],
        ["toy_cases", "unreliable values", "None stated (toy)."],
        [
            "toy_cases",
            "data checks",
            "No checks written for this source run on these numbers. Only the general checks run: "
            "that the table has rows, and a warning when an optional column is empty in every row. Compare with "
            "the publisher's page before relying on them.",
        ],
        ["toy_cases", "review", DRAFT_NOTE],
    ]
    # Only the source asked about: another source's caveats live in its own catalog entry, never added here.
    assert len(cav["rows"]) == 5
    assert _json(tools.list_caveats(registry, source_id="nope", fmt="json"))["rows"] == []
    assert _json(tools.list_caveats(registry, condition="mumps", fmt="json"))["rows"] == []


def test_query_sql_tool_exact(registry: Registry, lake: Path) -> None:
    eng = Engine(registry=registry, lake=lake)
    out = _json(tools.query_sql(eng, "SELECT count(*) AS n FROM toy_cases", fmt="json"))
    # The count across states takes in the toy's total row, so the same count without it comes beside it (#298).
    assert out["columns"] == ["n", "n_without_total_rows"] and out["rows"] == [[6, 5]]
    assert out["notes"][:2] == [
        "SQL run: " + out["notes"][0][9:],
        "Method: Read-only SQL. " + out["notes"][1][23:],
    ]
    assert "n_without_total_rows beside it gives the same figure without them." in out["notes"][1]
    assert out["notes"][0].startswith("SQL run: SELECT")
    assert out["notes"][2] == (
        "Name the source in your answer as: CDC, Toy notifiable condition cases by state and year (toy_cases)"
    )
    assert out["notes"][3].startswith(
        "Citation, give only when asked for sources or a citation: Centers for "
    )
    assert out["notes"][4].startswith("Provenance for toy_cases: (audit record, never quote it in a reply) ")
    assert "retrieved_at 2026-11-24T12:00:00; raw file sha256 " in out["notes"][4]
    assert "contract_status: draft" in out["notes"][4]
    bad = _json(tools.query_sql(eng, "DELETE FROM toy_cases", fmt="json"))
    assert bad["message"].startswith("That query can't run: ") and bad["message"].endswith(
        " The other tools (get_series, describe_dataset) can usually answer the same question."
    )
    assert bad["refused"] != "refused"


def test_plain_and_refusal_shapes(registry: Registry, tmp_path: Path) -> None:
    eng = Engine(registry=registry, lake=tmp_path / "none")
    try:
        eng.manifest("toy_cases")
    except Exception as e:  # noqa: BLE001 - checking the plain words of the refusal
        msg = tools.plain(e)
        assert msg.endswith(
            " Run the Something's wrong helper, which walks you through loading this source again."
        )
        assert tools.refusal(e, "json") == {
            "message": msg,
            "refused": "no_snapshot",
            "next_step": "Run the Something's wrong helper, which walks you through loading this source again.",
        }
        assert tools.refusal(e) == (
            f"{msg}\nWhat to do next: Run the Something's wrong helper, which walks you through "
            "loading this source again."
        )
    assert tools.refusal(ValueError("x"), "json")["refused"] == "error"  # type: ignore[index]
    assert tools.message("hi", "json", a=1) == {"message": "hi", "a": 1}
    assert tools.message("hi") == "hi"
    eng = Engine(registry=registry, lake=registry.root / "no-lake", hub=None, fetch_at_run_time=False)
    assert tools.find_prior_work(registry, eng, condition="C. auris", geography="Michigan", fmt="json") == {
        "message": "Prior work isn't searched here yet: this registry holds no conference abstract index, so nothing "
        "is listed rather than a partial list.",
        "refused": "index_not_built",
        "next_step": "Search PubMed for 'C. auris' in Michigan.",
    }


# ------------------------------------------------- #37: whole counts, one series line, both casings of a place

DECIMAL_CONTRACT = CONTRACT.replace(
    "physicalType: BIGINT\n        logicalType: integer", "physicalType: DOUBLE\n        logicalType: number"
)
TWICE_SEMANTIC = SEMANTIC + (
    "  - {condition: syphilis, label: Syphilis, metric: case_count, measure: cases, filters: {condition: Syphilis},"
    " location_dimension: state, time_dimension: year}\n"
)
CASED_RECORDS = [
    {"states": "MICHIGAN", "year": "2022", "label": "Legionellosis", "m1": "14119", "m2": "3.0"},
    {"states": "MICHIGAN", "year": "2023", "label": "Legionellosis", "m1": "2.5", "m2": "3.1"},
    {"states": "AMERICAN SAMOA", "year": "2022", "label": "Legionellosis", "m1": "1", "m2": "2.0"},
    {"states": "American Samoa", "year": "2023", "label": "Legionellosis", "m1": "2", "m2": "4.0"},
]


@pytest.fixture
def cased(tmp_path: Path) -> tuple[Registry, Engine]:
    reg = load_registry(write_registry(tmp_path / "reg", contract=DECIMAL_CONTRACT, semantic=TWICE_SEMANTIC))
    lake = tmp_path / "lake"
    lake.mkdir()
    f = tmp_path / "c.ndjson"
    write_ndjson(f, CASED_RECORDS)
    build_snapshot(
        lake, reg.get("toy_cases"), [raw_fetch("https://data.cdc.gov/resource/c.json", CASED_RECORDS)], [f]
    )
    return reg, Engine(registry=reg, lake=lake, hub=None)


def test_a_whole_count_is_given_without_a_decimal_point(cased: tuple[Registry, Engine]) -> None:
    reg, eng = cased

    def values(**kw: Any) -> list[str]:
        out = _json(
            tools.get_series(reg, eng, condition="legionellosis", locations=["Michigan"], fmt="json", **kw)
        )
        return [repr(r[2]) for r in out["rows"]]

    assert values(measure="cases") == ["14119", "2.5"]  # a fraction is never rounded away
    assert values(measure="rate") == ["3.0", "3.1"]  # a rate is as published


def test_describe_dataset_says_each_series_once(cased: tuple[Registry, Engine]) -> None:
    reg, eng = cased
    text = str(tools.describe_dataset(reg, "toy_cases", eng))
    line = next(ln for ln in text.splitlines() if ln.startswith("- condition='syphilis'"))
    assert line == "- condition='syphilis': Syphilis (cases)"
    info = _json(tools.describe_dataset(reg, "toy_cases", eng, fmt="json"))
    assert [c["query_condition"] for c in info["conditions"]].count("syphilis") == 2  # JSON as before


def test_two_casings_of_a_place_are_one_entry_in_text_and_two_in_json(cased: tuple[Registry, Engine]) -> None:
    reg, eng = cased
    both = "AMERICAN SAMOA / American Samoa"
    text = str(tools.describe_dataset(reg, "toy_cases", eng))
    assert f"{both}, MICHIGAN. {tools.BOTH_CASINGS}" in text
    info = _json(tools.describe_dataset(reg, "toy_cases", eng, fmt="json"))
    assert info["dimension_values"]["state"]["values"] == ["AMERICAN SAMOA", "American Samoa", "MICHIGAN"]

    def declined(fmt: tools.Fmt) -> Any:
        return tools.get_series(reg, eng, condition="legionellosis", locations=["Guam"], fmt=fmt)

    assert f"toy_cases places: {both}, Michigan" in str(declined("csv"))
    assert (
        _json(declined("json"))["available"]["toy_cases places"] == "AMERICAN SAMOA, American Samoa, Michigan"
    )
    served = asyncio.run(
        build_server(reg, eng).call_tool(
            "get_series", {"condition": "legionellosis", "locations": ["Guam"], "fmt": "json"}
        )
    )
    assert served.structured_content["result"]["available"] == _json(declined("json"))["available"]


def test_a_gbd_hand_off_for_a_later_year_says_which_year_the_call_is_for() -> None:
    # #915: "Legionellosis DALYs" to 2025 gave a 2023 call with no word about it.
    reg = load_registry(Path(__file__).resolve().parents[1])
    out = tools.get_aligned_with_gbd(
        reg, Engine(registry=reg, lake=Path("no-lake")), condition="Legionellosis DALYs", year_start=2025, fmt="json",
    )  # fmt: skip
    assert isinstance(out, dict), out
    capped = "(GBD's estimates end in 2023, so this call is for 2023, not 2025)"
    assert out["outside_registry"] and all(capped in call for call in out["outside_registry"]), out
