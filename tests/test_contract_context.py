"""The contracts' `context` (ODCS v3.2.0; ADR 0007): guidance for readers and AI tools, never a new fact."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import analysis, revisions, tools
from health_data_registry.query import Engine
from health_data_registry.registry import (
    ConstraintNote,
    Context,
    Dataset,
    Registry,
    RegistryError,
    _check_beside_sources,
    _check_constraint_notes,
    definitions,
    load_registry,
    parse_contract,
)
from tests.fixture_lake_helpers import built, fixture_records, series

REPO = Path(__file__).resolve().parents[1]
REGISTRY = load_registry(REPO)


def _contexts(ds: Dataset) -> list[dict[str, Any]]:
    raw = ds.contract.raw
    return [c for c in (raw.get("context"), raw["schema"][0].get("context")) if c]


def _without_context(node: Any) -> Any:
    if isinstance(node, dict):
        return {k: _without_context(v) for k, v in node.items() if k != "context"}
    return [_without_context(v) for v in node] if isinstance(node, list) else node


WITH_CONTEXT = [ds.id for ds in REGISTRY if _contexts(ds)]
ANSWERS = {
    ds.id: queries
    for ds in REGISTRY
    if (
        queries := [
            s["answer"] for c in _contexts(ds) for s in c.get("verifiedStatements") or [] if "answer" in s
        ]
    )
}


@pytest.mark.parametrize("dataset_id", WITH_CONTEXT)
def test_context_cites_only_what_the_contract_already_cites(dataset_id: str) -> None:
    ds = REGISTRY.get(dataset_id)
    cited = set(definitions(_without_context(ds.contract.raw)))
    constraints = [c for level in _contexts(ds) for c in level.get("constraints") or []]
    assert set(definitions(constraints)) <= cited
    assert all(c["constraint"].startswith("Do not ") for c in constraints)
    ids = [c["id"] for c in constraints]
    assert len(set(ids)) == len(ids)


def _nndss(
    states: str, year: int, week: int, label: str, m3: str | None, flag: str | None = None
) -> dict[str, Any]:
    """One made-up NNDSS row: a summary area carries location2, a single jurisdiction location1."""
    row: dict[str, Any] = dict.fromkeys(fixture_records("cdc_nndss_weekly")[0])
    home = "location2" if "RESIDENTS" in states.upper() else "location1"
    return row | {
        "states": states, "year": str(year), "week": str(week), "label": label, "m3": m3, "m3_flag": flag, home: states,
        "m1_flag": "-", "m2_flag": "-", "m4_flag": "-",
    }  # fmt: skip


def _candida(year: int, topic: str, viewby: str, series: str, value: str) -> dict[str, Any]:
    """One made-up candidemia row."""
    return {"yearname": str(year), "topic": topic, "viewby": viewby, "series": series, "value": value}


def _abcs(
    bacteria: str, topic: str, viewby: str, viewby2: str | None, value: str, year: str = "2024"
) -> dict[str, Any]:
    """One made-up ABCs row: the five tables share their columns, and a rate is what the stored queries read."""
    return {
        "year": year, "bacteria": bacteria, "topic": topic, "viewby": viewby, "viewby2": viewby2,
        "units": "Per 100,000 population", "value": value,
    }  # fmt: skip


def _abcs_overall(bacteria: str, topic: str = "Case rates", value: str = "7.0") -> list[dict[str, Any]]:
    """The overall row a stored query asks for, beside an earlier year and an age row it must leave out."""
    return [
        _abcs(bacteria, topic, "Overall", None, value),
        _abcs(bacteria, topic, "Overall", None, "1.0", year="2023"),
        _abcs(bacteria, topic, "Age", "Overall", "99.0"),
    ]


GAS, GBS, HI = "group A Streptococcus", "group B Streptococcus", "Haemophilus influenzae"
MEN, SPN = "Neisseria meningitidis", "Streptococcus pneumoniae"


def _lab(pathogen: str, week: str, place: str, **counts: str) -> dict[str, Any]:
    """One made-up NSSP laboratory row; a suppressed count or percent is left out, as Socrata leaves it."""
    return {"pathogen": pathogen, "mmwr_week_start": week, "mmwr_week_end": week, "geography_type": "state",
            "geography_value": place, **counts}  # fmt: skip


CAURIS, LEGIONELLOSIS = "Candida auris, clinical", "Legionellosis"


def _vax(place: str, year: str, vaccine: str, estimate: str, dose: str = "") -> dict[str, Any]:
    """One made-up SchoolVaxView row."""
    kind = "National" if place in ("United States", "U.S. Median") else "States"
    return {
        "vaccine": vaccine, "dose": dose, "geography_type": kind, "geography": place, "year_season": year,
        "coverage_estimate": estimate, "survey_type": "Census", "foot_notes": "*",
    }  # fmt: skip


# Made-up rows for each source with stored queries, and what each query says of them, in the contract's order. CDC
# renamed its areas in 2025, so each place is there under both spellings.
STORED_QUERIES: dict[str, tuple[list[dict[str, Any]], list[list[list[Any]]]]] = {
    "cdc_abcs_group_a_strep": (
        [
            *_abcs_overall(GAS),
            _abcs(GAS, "Case rates", "Race", "White", "3.0"),
            _abcs(GAS, "Case rates", "Race", "Black", "2.0"),
        ],
        [[[2024, 7.0]], [["Black", 2.0], ["White", 3.0]]],
    ),
    "cdc_abcs_group_b_strep": (
        [
            *_abcs_overall(GBS),
            _abcs(GBS, "Case rates", "Infants, early and late-onset", "Late-onset", "0.3"),
            _abcs(GBS, "Case rates", "Infants, early and late-onset", "Early-onset", "0.2"),
            _abcs(GBS, "Case rates", "Early-onset, by race", "Black", "0.9"),
        ],
        [[[2024, 7.0]], [["Early-onset", 0.2], ["Late-onset", 0.3]]],
    ),
    "cdc_abcs_haemophilus_influenzae": (
        [
            *_abcs_overall(HI),
            _abcs(HI, "Serotypes", "Overall", "Non-b", "0.5"),
            _abcs(HI, "Serotypes", "Overall", "Hib", "0.1"),
            _abcs(HI, "Serotypes", "a through f", "Hib", "0.1"),
        ],
        [[[2024, 7.0]], [["Hib", 0.1], ["Non-b", 0.5]]],
    ),
    "cdc_abcs_meningococcal": (
        [
            *_abcs_overall(MEN),
            _abcs(MEN, "Serogroups", "Y", None, "0.2"),
            _abcs(MEN, "Serogroups", "B", None, "0.1"),
        ],
        [[[2024, 7.0]], [["B", 0.1], ["Y", 0.2]]],
    ),
    "cdc_abcs_pneumococcal": (
        [*_abcs_overall(SPN, "Case Rates"), *_abcs_overall(SPN, "Death Rates", "1.5")],
        [[[2024, 7.0]], [[2024, 1.5]]],
    ),
    "cdc_nndss_weekly": (
        [
            _nndss("MICHIGAN", 2024, 51, CAURIS, "8"),
            _nndss("MICHIGAN", 2024, 52, CAURIS, "9"),
            _nndss("Michigan", 2025, 1, CAURIS, "2"),
            _nndss("Michigan", 2025, 2, CAURIS, None, "-"),
            _nndss("OHIO", 2024, 52, CAURIS, "12"),
            _nndss("KANSAS", 2024, 29, CAURIS, "1"),
            _nndss("KANSAS", 2024, 52, CAURIS, None, "-"),
            _nndss("FLORIDA", 2024, 52, CAURIS, None, "N"),
            _nndss("US RESIDENTS", 2024, 52, CAURIS, "21"),
            _nndss("US RESIDENTS", 2024, 52, LEGIONELLOSIS, "70"),
            _nndss("U.S. Residents", 2025, 1, LEGIONELLOSIS, "3"),
            _nndss("MICHIGAN", 2024, 52, LEGIONELLOSIS, "5"),
        ],
        [
            [[2024, 52, 9], [2025, 1, 2]],
            [[2024, 52, 70], [2025, 1, 3]],
            [
                ["OHIO", 52, 12, None],
                ["MICHIGAN", 52, 9, None],
                ["KANSAS", 29, 1, None],
                ["FLORIDA", None, None, "N"],
            ],
        ],
    ),
    # Glabrata's share by year from the pooled sites only, then the all-cases incidence: never a site, another
    # species, or the age view's repeat of the total.
    "cdc_haicviz_candidemia": (
        [
            _candida(2018, "Species", "Area: All", "C. glabrata", "0.3"),
            _candida(2017, "Species", "Area: All", "C. glabrata", "0.2"),
            _candida(2017, "Species", "Area: All", "C. albicans", "0.4"),
            _candida(2017, "Species", "Area: Georgia", "C. glabrata", "0.5"),
            _candida(2018, "Incidence", "All cases", "All cases", "7.5"),
            _candida(2017, "Incidence", "All cases", "All cases", "6.5"),
            _candida(2017, "Incidence", "Age", "All cases", "6.5"),
            _candida(2017, "Mortality", "At hospital discharge", "All cases", "1.5"),
        ],
        [
            [[2017, 0.2], [2018, 0.3]],
            [[2017, 6.5], [2018, 7.5]],
        ],
    ),
    "cdc_nssp_lab_positivity": (
        [
            _lab("RSV", "2024-11-02", "MI", test_count="40.0", positive_count="10.0", percent_pos="25.0"),
            _lab("RSV", "2024-11-09", "MI", test_count="0.0", positive_count="0.0"),
            _lab("RSV", "2024-11-09", "OH", test_count="50.0", positive_count="10.0", percent_pos="20.0"),
            _lab("Influenza", "2024-11-02", "MI", test_count="50.0"),
        ],
        [
            [["2024-11-09", 0, 0, None], ["2024-11-02", 40, 10, 25.0]],
            [["Influenza", "MI"]],
        ],
    ),
    "cdc_schoolvaxview_kindergarten": (
        [
            _vax("Michigan", "2023-24", "MMR", "81.0"),
            _vax("Michigan", "2024-25", "MMR", "82.0"),
            _vax("Michigan", "2023-24", "Polio", "83.0"),
            _vax("Ohio", "2023-24", "MMR", "84.0"),
            _vax("Michigan", "2023-24", "Exemption", "1.5", "Any Exemption"),
            _vax("Michigan", "2023-24", "Exemption", "1.2", "Non-Medical Exemption"),
            _vax("U.S. Median", "2023-24", "MMR", "85.0"),
            _vax("United States", "2023-24", "MMR", "86.0"),
            _vax("United States", "2024-25", "MMR", "87.0"),
        ],
        [
            [["Michigan", 81.0, "Census", "*"]],
            [["Michigan", 1.5, "Census", "*"]],
            [["United States", 86.0], ["U.S. Median", 85.0]],
        ],
    ),
}


@pytest.mark.parametrize("dataset_id", sorted(ANSWERS))
def test_each_stored_query_gives_the_figures_it_should(dataset_id: str, tmp_path: Path) -> None:
    """A stored answer is a query a tool may run as it stands, so it has to pass the server's own guard and read the
    right rows: a misspelt label or place would answer nothing."""
    records, expected = STORED_QUERIES[dataset_id]
    engine, _manifest = built(tmp_path, dataset_id, records)
    got = []
    for sql in ANSWERS[dataset_id]:
        out = engine.query_sql(sql)
        # The server adds a column saying how many counts had no number; the query's own columns are compared.
        own = [n for n, name in enumerate(out["columns"]) if not name.endswith("_values_with_no_number")]
        got.append([[row[n] for n in own] for row in out["rows"]])
    assert got == expected


# ------------------------------------------------------------------------------- the context block in answers


def test_a_source_with_no_context_is_described_without_any_of_it() -> None:
    bare = next(ds for ds in REGISTRY if not _contexts(ds))
    assert bare.contract.context is None
    info = tools.describe_dataset(REGISTRY, bare.id, fmt="json")
    text = tools.describe_dataset(REGISTRY, bare.id)
    assert isinstance(info, dict) and "context" not in info
    assert "How to use this source:" not in str(text) and "What not to do with these figures:" not in str(
        text
    )


def _without_contract_context(ds_id: str) -> Registry:
    ds = REGISTRY.get(ds_id)
    bare = replace(ds, contract=replace(ds.contract, context=None))
    return replace(REGISTRY, datasets={**REGISTRY.datasets, ds_id: bare})


def test_describe_adds_the_context_and_changes_nothing_else() -> None:
    ds_id = "cdc_nndss_weekly"
    info = tools.describe_dataset(REGISTRY, ds_id, fmt="json")
    bare = tools.describe_dataset(_without_contract_context(ds_id), ds_id, fmt="json")
    assert isinstance(info, dict) and isinstance(bare, dict)
    context = info.pop("context")
    assert info == bare

    levels = _contexts(REGISTRY.get(ds_id))
    assert context["instructions"] == [c["instructions"] for c in levels]
    declared = [c for level in levels for c in level["constraints"]]
    assert [c["id"] for c in context["constraints"]] == [c["id"] for c in declared]
    by_id = {c["id"]: c for c in context["constraints"]}
    assert by_id["legionellosis-is-broader"]["sources"] == ["https://ndc.services.cdc.gov/"]
    assert by_id["summary-areas"]["sources"] == []
    assert [v["answer"] for v in context["verified_questions"]] == ANSWERS[ds_id]

    text = str(tools.describe_dataset(REGISTRY, ds_id))
    head, _, rest = text.partition("\n\nHow to use this source:\n")
    assert head.splitlines()[-1].startswith("Years: ")
    section, _, after = rest.partition("\n\nConditions you can ask for with get_series:\n")
    assert f"{head}\n\nConditions you can ask for with get_series:\n{after}" == str(
        tools.describe_dataset(_without_contract_context(ds_id), ds_id)
    )
    assert "\n\nWhat not to do with these figures:\n- Do not " in section
    assert "(source: https://ndc.services.cdc.gov/)" in section
    (heading,) = [x for x in section.splitlines() if x.startswith("Questions this source can answer")]
    # A stored query gives one figure a year; get_series also gives CDC's later one.
    assert "ask get_series first" in heading and "query_sql" in heading
    assert f"\n\n{heading}\n- How many" in section
    assert f"  {ANSWERS[ds_id][0]}" in section.splitlines()


def test_a_context_given_as_a_string_is_instructions_alone() -> None:
    ds = REGISTRY.get("cdc_nndss_weekly")
    schema = {k: v for k, v in ds.contract.raw["schema"][0].items() if k != "context"}
    doc = {**ds.contract.raw, "context": "Read one week.", "schema": [schema]}
    contract = parse_contract(doc, expected_id=ds.id)
    assert contract.context == Context(instructions=("Read one week.",))
    reg = replace(REGISTRY, datasets={**REGISTRY.datasets, ds.id: replace(ds, contract=contract)})
    text = str(tools.describe_dataset(reg, ds.id))
    assert "\n\nHow to use this source:\nRead one week.\n\nConditions you can ask for" in text
    info = tools.describe_dataset(reg, ds.id, fmt="json")
    assert isinstance(info, dict)
    assert info["context"] == {
        "instructions": ["Read one week."],
        "constraints": [],
        "verified_questions": [],
    }


def _two_levels(contract_level: dict[str, Any], table_level: dict[str, Any]) -> Context | None:
    ds = REGISTRY.get("cdc_nndss_weekly")
    schema = {**ds.contract.raw["schema"][0], "context": table_level}
    doc = {**ds.contract.raw, "context": contract_level, "schema": [schema]}
    return parse_contract(doc, expected_id=ds.id).context


def test_a_question_asked_at_both_levels_keeps_the_tables_answer() -> None:
    asked = [{"question": "Which areas?", "answer": a} for a in ("SELECT 1", "SELECT 2")]
    context = _two_levels({"verifiedStatements": asked[:1]}, {"verifiedStatements": asked[1:]})
    assert context is not None
    assert [(v.question, v.answer) for v in context.verified] == [("Which areas?", "SELECT 2")]


def test_two_constraints_with_one_id_fail_the_load() -> None:
    first, second = ({"id": "same", "constraint": f"Do not {x}."} for x in ("add weeks", "add areas"))
    with pytest.raises(RegistryError, match="two context constraints have the id 'same'"):
        _two_levels({"constraints": [first]}, {"constraints": [second]})
    unnamed = _two_levels(
        *({"constraints": [{"constraint": c["constraint"]}]} for c in (first, second))
    )  # an id is optional
    assert unnamed is not None and len(unnamed.constraints) == 2
    assert [c["id"] for c in tools._context_fields(unnamed)["context"]["constraints"]] == [None, None]


def test_a_verified_question_with_no_answer_is_given_alone() -> None:
    ds = REGISTRY.get("cdc_nndss_weekly")
    schema = {k: v for k, v in ds.contract.raw["schema"][0].items() if k != "context"}
    asked = {"verifiedStatements": [{"question": "Which areas reported none?"}]}
    doc = {**ds.contract.raw, "context": asked, "schema": [schema]}
    contract = parse_contract(doc, expected_id=ds.id)
    reg = replace(REGISTRY, datasets={**REGISTRY.datasets, ds.id: replace(ds, contract=contract)})
    text = str(tools.describe_dataset(reg, ds.id))
    heading = "Questions this source can answer:"  # no query to run is promised
    assert f"\n\n{heading}\n- Which areas reported none?\n\nConditions you can ask for" in text


# ------------------------------------------------------------------------- constraints beside the figures

PLACES = {"Michigan": "26", "Ohio": "39"}
YEARS = (2022, 2023, 2024, 2025)
NOTE = "with these figures: "


def _said(ds_id: str, constraint: str) -> str:
    context = REGISTRY.get(ds_id).contract.context
    assert context is not None
    (text,) = [c.text for c in context.constraints if c.id == constraint]
    return f"{ds_id}: {NOTE}{text} (from this source's contract)"


BROADER = _said("cdc_nndss_weekly", "legionellosis-is-broader")
NOT_WEEKLY = _said("cdc_nndss_annual_tables", "not-the-weekly-tables")


@pytest.fixture(scope="module")
def nndss(tmp_path_factory: pytest.TempPathFactory) -> Engine:
    """Made-up Michigan and Ohio rows in both NNDSS tables, with made-up Census populations."""
    weekly = [
        _nndss(
            place.upper(), year, 53 if year == 2025 else 52, label, str(cases + year - YEARS[0])
        )  # 2025 has 53 MMWR weeks
        for place, cases in (("Michigan", 40), ("Ohio", 70))
        for year in YEARS
        for label in (LEGIONELLOSIS, CAURIS, "Tuberculosis")
    ]
    cell = fixture_records("cdc_nndss_annual_tables")[0]
    annual = [
        cell | {"Reporting Area": place, "column_header": header, "cell_text": "12"}
        for place in PLACES
        for header in (LEGIONELLOSIS, "Candida auris, Clinical\u2020", "Tuberculosis")
    ]
    # The table's own codes for a cell with no number, which its quality check needs to see.
    annual += [
        cell | {"Reporting Area": "Vermont", "cell_text": "\u2014"},
        cell | {"Reporting Area": "Vermont", "column_header": "Tuberculosis", "cell_text": "N"},
    ]
    county = fixture_records("census_county_pop")[0]
    by_county = [
        county | {"STATE": code, "STNAME": place, "CTYNAME": place, "YEAR": str(year)}
        for place, code in PLACES.items()
        for year in YEARS
    ]
    by_age = [
        r | {"NAME": place, "STATE": code, "YEAR": str(year)}
        for place, code in PLACES.items()
        for year in YEARS
        for r in fixture_records("census_state_pop_age")
    ]
    tmp = tmp_path_factory.mktemp("nndss")
    loads = {
        "cdc_nndss_weekly": weekly,
        "cdc_nndss_annual_tables": annual,
        "census_county_pop": by_county,
        "census_state_pop_age": by_age,
    }
    engine, *_ = [built(tmp, ds_id, records)[0] for ds_id, records in loads.items()]
    return engine


def _series(e: Engine, condition: str, **ask: Any) -> Any:
    return tools.get_series(e.registry, e, condition=condition, locations=["Michigan"], fmt="json", **ask)


def _rate(e: Engine, condition: str, **ask: Any) -> Any:
    return analysis.get_rate(
        e.registry, e, condition=condition, year=2023, locations=["Michigan"], fmt="json", **ask
    )


def _trend(e: Engine, condition: str, **ask: Any) -> Any:
    return analysis.get_trend(
        e.registry,
        e,
        condition=condition,
        location="Michigan",
        year_start=2022,
        year_end=2024,
        fmt="json",
        **ask,
    )


def _compare(e: Engine, condition: str, **ask: Any) -> Any:
    return analysis.compare_rates(
        e.registry, e, condition=condition, location="Michigan", year=2023, other_location="Ohio",
        source_id="cdc_nndss_weekly", fmt="json", **ask,
    )  # fmt: skip


def _aligned(e: Engine, condition: str, **ask: Any) -> Any:
    return tools.get_aligned_with_gbd(
        e.registry, e, condition=condition, locations=["Michigan"], fmt="json", **ask
    )


def _publications(e: Engine, condition: str, **ask: Any) -> Any:
    return revisions.compare_publications(e.registry, e, condition=condition, year=2023, fmt="json", **ask)


Ask = Callable[..., Any]
ASKS: tuple[Ask, ...] = (_series, _rate, _trend, _compare, _aligned, _publications)


def _constraint_notes(out: Any) -> list[str]:
    return [n for n in out["notes"] if NOTE in n]


@pytest.mark.parametrize("ask", ASKS)
def test_a_legionellosis_answer_carries_the_constraint_once(ask: Ask, nndss: Engine) -> None:
    out = ask(nndss, LEGIONELLOSIS)
    assert out["rows"]
    assert out["notes"].count(BROADER) == 1


# C. auris has no trend here: CDC's case status changed in 2023, so too few of these years are one series.
OTHERS = [(ask, "Tuberculosis") for ask in ASKS] + [(ask, CAURIS) for ask in ASKS if ask is not _trend]


@pytest.mark.parametrize(("ask", "condition"), OTHERS)
def test_an_answer_about_another_condition_does_not(ask: Ask, condition: str, nndss: Engine) -> None:
    out = ask(nndss, condition)
    assert out["rows"] and BROADER not in out["notes"]


LEGIONNAIRES = "Legionnaires' disease"


def test_a_synonym_note_that_says_the_constraint_stands_in_for_it(nndss: Engine) -> None:
    out = _series(nndss, LEGIONNAIRES)
    assert out["rows"] and BROADER not in out["notes"]
    assert any(n.startswith(f"cdc_nndss_weekly: '{LEGIONNAIRES}' is read as") for n in out["notes"])


def test_a_synonym_note_that_does_not_say_it_keeps_the_constraint(nndss: Engine) -> None:
    out = _series(nndss, "Legionella")
    assert out["rows"] and out["notes"].count(BROADER) == 1
    assert any(n.startswith("cdc_nndss_weekly: 'Legionella' is read as") for n in out["notes"])


@pytest.mark.parametrize("ask", [ask for ask in ASKS if ask is not _series])
def test_every_other_answer_has_the_synonym_note_once_and_does_not_repeat_it(ask: Ask, nndss: Engine) -> None:
    out = ask(nndss, LEGIONNAIRES)
    assert out["rows"] and BROADER not in out["notes"]
    said = [n for n in out["notes"] if f"'{LEGIONNAIRES}' is read as" in n]
    assert len(said) == 1 and said[0].startswith("cdc_nndss_weekly: ")


@pytest.mark.parametrize("ask", [ask for ask in ASKS if ask is not _series])
def test_every_other_answer_keeps_a_constraint_its_synonym_note_does_not_say(ask: Ask, nndss: Engine) -> None:
    out = ask(nndss, "Legionella")
    assert out["rows"] and out["notes"].count(BROADER) == 1
    assert len([n for n in out["notes"] if n.startswith("cdc_nndss_weekly: 'Legionella' is read as")]) == 1


@pytest.mark.parametrize("condition", [LEGIONELLOSIS, "Tuberculosis"])
def test_a_constraint_beside_another_source_is_said_only_where_both_are_shown(
    condition: str, nndss: Engine
) -> None:
    """The annual tables' constraint: with the weekly figures only, and left to the general caveats where the answer
    carries them (get_series)."""
    assert _rate(nndss, condition)["notes"].count(NOT_WEEKLY) == 1
    alone = _rate(nndss, condition, source_id="cdc_nndss_annual_tables")
    assert alone["rows"] and NOT_WEEKLY not in alone["notes"]
    both = _series(nndss, condition)
    assert {r[both["columns"].index("source_id")] for r in both["rows"]} == {
        "cdc_nndss_weekly",
        "cdc_nndss_annual_tables",
    }
    assert NOT_WEEKLY not in both["notes"]
    assert any("never merged" in n for n in both["notes"])  # the caveat that says it


@pytest.mark.parametrize("ask", ASKS)
def test_the_constraints_change_no_figure(ask: Ask, nndss: Engine) -> None:
    reg = nndss.registry
    bare = {
        ds.id: replace(ds, semantic=ds.semantic.model_copy(update={"constraint_notes": []})) for ds in reg
    }
    silent = Engine(registry=replace(reg, datasets=bare), lake=nndss.lake, hub=None, fetch_at_run_time=False)
    said, quiet = ask(nndss, LEGIONELLOSIS), ask(silent, LEGIONELLOSIS)
    assert said["columns"] == quiet["columns"] and said["rows"] == quiet["rows"]
    assert not _constraint_notes(quiet)
    assert [n for n in said["notes"] if n not in _constraint_notes(said)] == quiet["notes"]


@pytest.mark.parametrize("told", [True, False])
def test_an_answer_with_the_publishers_own_figures_carries_it_unless_the_caveats_say_it(
    told: bool, tmp_path: Path
) -> None:
    """published.py's answers hold every general caveat, so a said_in_caveats constraint is left out of them."""
    ds_id = "cdc_fluview_ilinet"
    engine, _manifest = built(tmp_path, ds_id)
    ds = engine.registry.get(ds_id)
    note = ConstraintNote(constraint="ili-is-not-influenza", said_in_caveats=told)
    held = replace(ds, semantic=ds.semantic.model_copy(update={"constraint_notes": [note]}))
    reg = replace(engine.registry, datasets={**engine.registry.datasets, ds_id: held})
    mine = Engine(registry=reg, lake=engine.lake, hub=None, fetch_at_run_time=False)
    s = next(x for x in ds.semantic.series if not x.week_dimension)
    year = max(r["year"] for r in series(mine, condition=s.condition))
    out = analysis.get_rate(
        reg, mine, condition=s.condition, year=year, locations=[], source_id=ds_id, fmt="json"
    )
    assert isinstance(out, dict)
    assert out["rows"] and (_said(ds_id, "ili-is-not-influenza") in out["notes"]) is not told


@pytest.mark.parametrize(
    "bad",
    [
        {"constraint": "nothing"},
        {"series": ["Nothing"]},
        {"conditions": ["Nothing"]},
        {"said_with_synonyms": ["Nothing"]},
    ],
)
def test_a_note_about_nothing_in_the_source_fails_the_load(bad: dict[str, Any]) -> None:
    ds = REGISTRY.get("cdc_nndss_weekly")
    note = ConstraintNote(**{"constraint": "legionellosis-is-broader", **bad})
    semantic = ds.semantic.model_copy(update={"constraint_notes": [note]})
    with pytest.raises(RegistryError, match="constraint_notes names"):
        _check_constraint_notes(ds.id, ds.entry, ds.contract, semantic)


@pytest.mark.parametrize("beside", ["nothing", "cdc_nndss_weekly"])
def test_beside_source_names_another_catalogued_source(beside: str) -> None:
    ds = REGISTRY.get("cdc_nndss_weekly")
    note = ConstraintNote(constraint="legionellosis-is-broader", beside_source=beside)
    held = replace(ds, semantic=ds.semantic.model_copy(update={"constraint_notes": [note]}))
    with pytest.raises(RegistryError, match="beside_source"):
        _check_beside_sources({ds.id: held})
