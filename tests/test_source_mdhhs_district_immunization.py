"""MDHHS's legislative district dashboards' Immunizations tabs (mdhhs_senate_district_immunization,
mdhhs_house_district_immunization) through the real catalog and tools, read from a private store of made-up rows
(hard rule 5; the terms forbid copying)."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import analysis, geo, tools
from health_data_registry.adapters.tableau import view_url
from health_data_registry.query import Engine
from health_data_registry.registry import load_registry
from tests.district_helpers import HOUSE, MMR, SENATE, district_engine
from tests.mdhhs_pdf_helpers import ROOT, fixture_records, quality_of


@pytest.fixture(scope="module")
def districts(tmp_path_factory: pytest.TempPathFactory) -> Engine:
    return district_engine(tmp_path_factory.mktemp("lake"))


def _asked(eng: Engine, condition: str, location: str) -> dict[str, Any]:
    out = tools.get_series(eng.registry, eng, condition=condition, locations=[location], fmt="json")
    assert isinstance(out, dict)
    return out


def _rows(eng: Engine, condition: str, location: str) -> list[dict[str, Any]]:
    out = _asked(eng, condition, location)
    return [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]


@pytest.mark.parametrize(
    ("asked", "said", "source"),
    [
        ("Senate District 3", "Senate District 3", SENATE),
        ("Senate District 03", "Senate District 3", SENATE),
        ("Michigan Senate District 3", "Senate District 3", SENATE),
        ("Senate District 3, Michigan", "Senate District 3", SENATE),
        ("Michigan State Senate District 3", "Senate District 3", SENATE),
        ("Michigan's Senate District 3", "Senate District 3", SENATE),
        ("House District 3", "House District 3", HOUSE),
    ],
)
def test_a_district_is_answered_by_its_chamber_and_number(
    districts: Engine, asked: str, said: str, source: str
) -> None:
    (row,) = _rows(districts, MMR, asked)
    assert (row["location"], row["source_id"]) == (said, source)
    assert row["value"] is not None


@pytest.mark.parametrize("place", ["Michigan", "Wayne County, Michigan", "Ohio Senate District 3"])
def test_a_district_figure_is_never_given_for_the_state_or_a_county(districts: Engine, place: str) -> None:
    assert not _asked(districts, MMR, place).get("rows")


def test_a_figure_the_dashboard_does_not_show_keeps_its_words(districts: Engine) -> None:
    (row,) = _rows(districts, "Varicella Vaccination", "Senate District 3")
    assert row["value"] is None and row["flag"] == "Not Displayed"


def test_the_checks_pass_on_the_fixture_and_fail_on_a_repeat_a_missing_district_or_a_percent_over_100(
    districts: Engine,
) -> None:
    records = fixture_records(SENATE)
    good = quality_of(districts, SENATE, records)
    assert not good.rule_errors and [r["test"] for r in good.results if r["status"] != "pass"] == []
    over = {**records[0], "MAX(value (Sen!MCIR)) (alias)": "101.00", "MAX(State AVG) (alias)": "101.00"}
    broken = [*records[1:], records[1], over]
    failed = {r["test"] for r in quality_of(districts, SENATE, broken).results if r["status"] != "pass"}
    assert any("percent_in_range" in t for t in failed)
    assert any("one_row_per_district" in t for t in failed)
    assert any("state_average_in_range" in t for t in failed)
    blank = [
        {**r, "MAX(State AVG) (alias)": None, "MAX(Denominator 5Yr Olds) (alias)": None} for r in records
    ]
    empty = {r["test"] for r in quality_of(districts, SENATE, blank).results if r["status"] != "pass"}
    assert any("some_denominators_present" in t for t in empty)
    assert any("some_state_averages_present" in t for t in empty)
    short = quality_of(districts, SENATE, records[1:])
    assert any("every_district_once" in r["test"] for r in short.results if r["status"] != "pass")


def test_a_filter_value_with_commas_is_asked_as_one_value() -> None:
    entry = load_registry(ROOT).get(SENATE).entry
    url = view_url(entry, "Immunizations", {"Vaccine Name": MMR})
    assert "Measles%5C%2C%20Mumps%5C%2C%20and%20Rubella" in url


def test_the_two_chambers_read_every_vaccine_and_status() -> None:
    for source in (SENATE, HOUSE):
        (view,) = load_registry(ROOT).get(source).entry.source.tableau.views
        assert [len(v) for v in view.filters.values()] == [2, 3]


@pytest.mark.parametrize(
    "question",
    ["MMR coverage in Michigan Senate District 3", "childhood vaccination by House district in Michigan"],
)
def test_a_district_question_that_names_the_state_is_not_turned_away(
    districts: Engine, question: str
) -> None:
    verdicts = _district_verdicts(districts, question)
    assert "yes" in verdicts and "no" not in verdicts


def _district_verdicts(eng: Engine, question: str) -> list[str]:
    out = tools.suggest_datasets(eng.registry, question, engine=eng, fmt="json")
    assert isinstance(out, dict)
    return [r[1] for r in out["rows"] if r[0] in (SENATE, HOUSE)]


def test_a_senate_answer_names_only_the_senate_dashboard(districts: Engine) -> None:
    named = [
        n for n in _asked(districts, MMR, "Senate District 3")["notes"] if n.startswith("Name the source")
    ]
    assert len(named) == 1 and "Senate district" in named[0]


def test_a_senate_and_a_house_district_are_not_said_to_share_no_period(districts: Engine) -> None:
    out = analysis.compare_rates(
        districts.registry, districts, condition=MMR, location="Senate District 3",
        other_location="House District 4", year=2024, fmt="json",
    )  # fmt: skip
    said = " ".join(out["notes"])
    assert "has no figure for House District 4 in 2024" in said and "share no period" not in said


def test_a_senate_rate_or_comparison_cites_only_the_senate_dashboard(districts: Engine) -> None:
    for out in (
        analysis.get_rate(
            districts.registry, districts, condition=MMR, locations=["Senate District 3"], year=2024, fmt="json"
        ),
        analysis.compare_rates(
            districts.registry, districts, condition=MMR, location="Senate District 3",
            other_location="Senate District 4", year=2024, fmt="json",
        ),
    ):  # fmt: skip
        assert isinstance(out, dict)
        named = [n for n in out["notes"] if n.startswith("Name the source")]
        assert len(named) == 1 and "Senate district" in named[0]
        assert not [n for n in out["notes"] if "is published as" in n and "House" in n]


def test_with_nothing_in_the_store_a_district_is_not_called_uncovered(tmp_path: Path) -> None:
    empty = Engine(registry=load_registry(ROOT), lake=tmp_path, hub=None, fetch_at_run_time=False)
    out = _asked(empty, MMR, "Senate District 3")
    assert not out["rows"] and out.get("refused") == ["source_unreadable"]
    assert "don't cover" not in str(out)


@pytest.mark.parametrize("question", ["MMR coverage in Senate District 3", "MMR in House District 12"])
def test_a_district_question_without_the_state_is_not_turned_away(districts: Engine, question: str) -> None:
    verdicts = _district_verdicts(districts, question)
    assert verdicts and "no" not in verdicts


@pytest.mark.parametrize("read", [tools.get_series, tools.get_aligned_with_gbd])
@pytest.mark.parametrize("written", ["{} District {}", "Michigan {} District {}", "{} District {:02d}"])
def test_every_district_asked_in_one_list_is_answered(
    districts: Engine, monkeypatch: pytest.MonkeyPatch, read: Callable[..., Any], written: str
) -> None:
    """Many district numbers are also a state's FIPS code (23 is Maine's): none is read as that state, and one
    district never costs the others their figures."""
    monkeypatch.setenv("HDR_PAGE_CHARS", "10000000")  # one page, so every row is in this answer
    # 26 is Michigan's own code, so a list holding it was read even before the fix: it is asked apart.
    every = [("Senate", n) for n in range(1, 39) if n != 26] + [
        ("House", n) for n in range(1, 111) if n != 26
    ]
    places = [written.format(chamber, n) for chamber, n in every]
    out = read(districts.registry, districts, condition=MMR, locations=places, fmt="json")
    place = next(c for c in ("location", "location_as_published") if c in out["columns"])
    got = {row[out["columns"].index(place)] for row in out["rows"]}
    assert got == {f"{chamber} District {n}" for chamber, n in every}


@pytest.mark.parametrize("written", ["{} District {}", "Michigan {} District {}", "{} District {:02d}"])
def test_no_district_asked_alone_is_left_unread(written: str) -> None:
    reg = load_registry(ROOT)
    for source, chamber, count in ((SENATE, "Senate", 38), (HOUSE, "House", 110)):
        asked = [written.format(chamber, n) for n in range(1, count + 1)]
        assert [a for a in asked if tools.not_read_live(reg.get(source), [a])] == []


@pytest.mark.parametrize("asked", ["House District #12", "Senate District No. 23", "senate district 23."])
def test_a_district_number_is_not_a_state_code_however_it_is_written(asked: str) -> None:
    assert geo.key_for(asked) is None


@pytest.mark.parametrize(
    ("asked", "key"),
    [
        ("23", "US-23"),
        ("Travis County 48", "US-48"),
        ("Wayne County, Michigan", "US-26"),
        ("Wayne County MI", "US-26"),
        ("Senate District 23, Michigan", "US-26"),
        ("Ward 12", "US-12"),
    ],
)
def test_codes_and_county_names_outside_a_district_number_resolve_as_before(asked: str, key: str) -> None:
    assert geo.key_for(asked) == key
