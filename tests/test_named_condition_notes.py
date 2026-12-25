"""An analysis answer says once how a short or everyday name was read, as get_series does.

Every analysis tool, for counts and for a publisher's own figures, and only when that name was asked. The synonyms
here are made up and added to a loaded registry; synthetic rows only (hard rule 5).
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import analysis, published, tools
from health_data_registry.query import Engine
from health_data_registry.registry import ConditionSynonym, load_registry
from tests.analysis_helpers import build
from tests.fixture_lake_helpers import built, fixture_records
from tests.published_measures_helpers import RESP, RESP_RECORDS, ROOT, _lake

SHORT = "toyname"
NOTE = "Made-up note on what this name covers."
FLU = "FluSurv-NET"


def _named(engine: Engine, ds_id: str, label: str) -> None:
    synonym = ConditionSynonym(
        synonym=SHORT, labels=[label], kind="other_name", source="https://www.cdc.gov/x", quote="q", note=NOTE
    )
    source = engine.registry.get(ds_id)
    if label not in source.entry.conditions.labels:  # the toy catalog declares none
        source.entry.conditions.labels.append(label)
    source.semantic.condition_synonyms.append(synonym)


@pytest.fixture(scope="module")
def counts(tmp_path_factory: pytest.TempPathFactory) -> Engine:
    _, engine = build(tmp_path_factory.mktemp("counts"))
    _named(engine, "toy_weekly", "Legionellosis")
    return engine


@pytest.fixture(scope="module")
def aged(tmp_path_factory: pytest.TempPathFactory) -> Engine:
    _, engine = build(tmp_path_factory.mktemp("aged"))
    _named(engine, "toy_age", "Salmonellosis")
    return engine


@pytest.fixture(scope="module")
def own(tmp_path_factory: pytest.TempPathFactory) -> Engine:
    """RESP-NET's made-up published rates."""
    tmp = tmp_path_factory.mktemp("own")
    registry = load_registry(ROOT)
    _lake(tmp, registry, RESP, "https://data.cdc.gov/resource/kvib-3txy.json", RESP_RECORDS)
    engine = Engine(registry=registry, lake=tmp / "lake", hub=None, fetch_at_run_time=False)
    _named(engine, RESP, FLU)
    return engine


Ask = Callable[[Engine, str], Any]


def _rate(place: str, year: int) -> Ask:
    return lambda e, c: analysis.get_rate(
        e.registry, e, condition=c, year=year, locations=[place], fmt="json"
    )


def _compare(place: str, year: int, **ask: Any) -> Ask:
    return lambda e, c: analysis.compare_rates(
        e.registry, e, condition=c, location=place, year=year, fmt="json", **ask
    )


def _trend(place: str, **ask: Any) -> Ask:
    return lambda e, c: analysis.get_trend(e.registry, e, condition=c, location=place, fmt="json", **ask)


def _adjust(place: str, year: int) -> Ask:
    return lambda e, c: analysis.age_adjust(e.registry, e, condition=c, location=place, year=year, fmt="json")


def _signal(place: str, year: int, week: int) -> Ask:
    return lambda e, c: analysis.check_signal(
        e.registry, e, condition=c, location=place, year=year, week=week, fmt="json"
    )


@pytest.mark.parametrize(
    ("engine", "label", "ask"),
    [
        ("counts", "Legionellosis", _rate("Michigan", 2023)),
        ("counts", "Legionellosis", _compare("Michigan", 2023, other_location="Ohio")),
        ("counts", "Legionellosis", _compare("Michigan", 2024, other_location="Ohio")),  # no population: no ratio
        ("counts", "Legionellosis", _trend("Michigan", year_start=2016, year_end=2023)),
        ("counts", "Legionellosis", _signal("Michigan", 2024, 20)),
        ("aged", "Salmonellosis", _adjust("Michigan", 2023)),
        ("aged", "Salmonellosis", _adjust("Ohio", 2023)),  # groups that can't be adjusted
        ("own", FLU, _rate("Overall", 2025)),
        ("own", FLU, _compare("Overall", 2025, other_year=2024)),
        ("own", FLU, _trend("Overall")),
        ("own", FLU, _signal("Overall", 2026, 46)),
        ("own", FLU, _signal("Georgia", 2025, 46)),  # no history, so no signal is worked out
        ("own", FLU, _trend("Georgia", year_start=2025, year_end=2025, weeks=60)),
    ],
    ids=["rate", "compare", "compare-no-ratio", "trend", "signal", "age", "age-none", "own-rate", "own-compare", "own-trend", "own-signal", "own-no-signal", "own-one-year"],
)  # fmt: skip
def test_an_analysis_says_how_the_name_was_read_once_and_only_when_it_was_asked(
    engine: str, label: str, ask: Ask, request: pytest.FixtureRequest
) -> None:
    eng: Engine = request.getfixturevalue(engine)
    by_name, by_label = ask(eng, SHORT), ask(eng, label)
    said = [n for n in by_name.get("notes", []) if NOTE in n]
    assert by_name["rows"] and len(said) == 1
    assert said[0].startswith(
        f"{'toy_weekly' if engine == 'counts' else 'toy_age' if engine == 'aged' else RESP}: "
    )
    assert not [n for n in by_label["notes"] if NOTE in n]


def test_the_publishers_own_rate_beside_a_count_brings_its_note(tmp_path: Path) -> None:
    """published.add_own_rates adds figures to a count answer in a note: their source's synonym note comes too."""
    registry = load_registry(ROOT)
    records = [
        {"STI": "Primary and secondary syphilis", "Year": "2023", "State Name": "Michigan", "State USPS": "MI",
         "State FIPS": "26", "Rate": "1.5", "Rate Category": "made up", "document_url": "https://www.cdc.gov/x.csv",
         "document_sha256": "1" * 64, "document_retrieved_at": "2026-12-11T00:00:00+00:00"}
    ]  # fmt: skip
    _lake(tmp_path, registry, "cdc_sti_state_rates", "https://www.cdc.gov/x.csv", records)
    engine = Engine(registry=registry, lake=tmp_path / "lake", hub=None, fetch_at_run_time=False)
    out = tools.Result(["location", "year", "rate_per_100k"], [["Michigan", 2023, None]])
    published.add_own_rates(registry, engine, out, "P&S syphilis", 2023, None, ["Michigan"], None)
    assert any("publisher's own rate" in n for n in out.notes)
    assert len([n for n in out.notes if "'P&S syphilis' is read as" in n]) == 1


@pytest.mark.parametrize("asked", ["C. difficile SIR", "C. diff SIR"])
def test_a_cms_ratio_says_it_is_hospital_onset_events_only(tmp_path: Path, asked: str) -> None:
    """The report that started this: get_rate and compare_rates gave the SIR without saying what it compares."""
    registry = load_registry(ROOT)
    records = [
        {"State": state, "Measure ID": f"HAI_6_{code}", "Measure Name": f"Clostridium Difficile (C.Diff){tail}",
         "Score": score, "Footnote": "", "Start Date": "01/01/2025", "End Date": "12/31/2025",
         "document_url": "https://data.cms.gov/x.csv", "document_sha256": "1" * 64,
         "document_retrieved_at": "2026-12-11T00:00:00+00:00"}
        for state, score in (("MI", "0.7"), ("OH", "0.9"))
        for code, tail in (("SIR", ""), ("CILOWER", ": Lower Confidence Limit"), ("CIUPPER", ": Upper Confidence Limit"))
    ]  # fmt: skip
    _lake(tmp_path, registry, "cms_hai_state", "https://data.cms.gov/x.csv", records)
    engine = Engine(registry=registry, lake=tmp_path / "lake", hub=None, fetch_at_run_time=False)
    for ask in (_rate("Michigan", 2025), _compare("Michigan", 2025, other_location="Ohio")):
        out = ask(engine, asked)
        assert out["rows"], out
        assert len([n for n in out["notes"] if "hospital-onset, laboratory-identified" in n]) == 1, out


def test_a_trend_says_how_the_name_was_read_for_a_series_shown_only_by_its_count_so_far(
    tmp_path: Path,
) -> None:
    """The weekly table holds only a year in progress, so it is in no fit: its count so far is still a figure shown."""
    record = dict.fromkeys(fixture_records("cdc_nndss_weekly")[0]) | {
        "states": "MICHIGAN", "location1": "MICHIGAN", "year": "2026", "week": "30", "label": "Legionellosis",
        "m3": "7", "m1_flag": "-", "m2_flag": "-", "m4_flag": "-",
    }  # fmt: skip
    cell = fixture_records("cdc_nndss_annual_tables")[0]
    annual = [
        cell | {"Reporting Area": "Michigan", "column_header": "Legionellosis", "cell_text": str(n), "table_year": y}
        for y, n in (("2021", 10), ("2022", 12), ("2023", 14))
    ]  # fmt: skip
    annual += [cell | {"Reporting Area": "Vermont", "cell_text": code} for code in ("\u2014", "N")]
    engine, _ = built(tmp_path, "cdc_nndss_weekly", [record])
    built(tmp_path, "cdc_nndss_annual_tables", annual)
    for ds_id in ("cdc_nndss_weekly", "cdc_nndss_annual_tables"):
        _named(engine, ds_id, "Legionellosis")
    out: Any = analysis.get_trend(
        engine.registry,
        engine,
        condition=SHORT,
        location="Michigan",
        fit_on="counts",
        fmt="json",
    )
    shown = {r[out["columns"].index("source_id")] for r in out["rows"]}
    assert shown == {"cdc_nndss_weekly", "cdc_nndss_annual_tables"}, out
    assert len([n for n in out["notes"] if n.startswith("cdc_nndss_weekly: 'toyname' is read as")]) == 1


def test_a_count_answer_carried_as_a_note_keeps_how_its_source_read_the_name() -> None:
    """compare_rates with no ratio from counts answers from the publisher's own rates, the count rows as a note."""
    read = f"toy_counts: '{SHORT}' is read as CDC's label 'X'. {NOTE}"
    held = tools.Result(["location", "cases"], [["Michigan", 5]], [read, "another note"])
    source = load_registry(ROOT).get(RESP)
    carried: list[str] = []

    def own(prior: list[str]) -> Any:
        carried.extend(prior)
        return tools.Result(["location"], [["Michigan"]])

    published.either(
        "json", SHORT, [(source, source.semantic.series[0])], lambda f: held, own, lambda r: False
    )
    assert read in carried and "another note" not in carried and "cases=5" in carried[0]
