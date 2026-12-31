"""MDHHS's Annual Review of STI Trends tables (mdhhs_sti_trends, and the edition before it) through the real catalog
and tools, read from a private store of made-up rows in the report's layout (hard rule 5; the terms forbid copying).

The earlier edition's made-up counts are twice the newer one's, so an answer that mixed the two would show.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import analysis, tools
from health_data_registry.query import Engine
from tests.mdhhs_pdf_helpers import (
    compared_by_race,
    fixture_records,
    labels_written,
    private_engine,
    quality_of,
    suggested,
    unread_label_rules,
)

NEW, OLD = "mdhhs_sti_trends", "mdhhs_sti_trends_2015_2024"
JURISDICTION = "Detroit Health Department jurisdiction"
PS = "Primary and secondary syphilis"


@pytest.fixture(scope="module")
def sti_editions(tmp_path_factory: pytest.TempPathFactory) -> Engine:
    """The server's engine over a private store holding both editions, as two fills leave it."""
    return private_engine(tmp_path_factory.mktemp("lake"), NEW, OLD)


def _answer(eng: Engine, condition: str = PS, *, year: int = 2024, **asked: Any) -> dict[str, Any]:
    question = {"condition": condition, "year_start": year, "year_end": year, "source_id": NEW} | asked
    question.setdefault("locations", ["Michigan"])
    out = tools.get_series(eng.registry, eng, fmt="json", **question)
    assert isinstance(out, dict)
    return out


def _sti_values(eng: Engine, condition: str = PS, **asked: Any) -> dict[tuple[str, str, str], float]:
    """(place, group as the series' label ends, measure): the figure."""
    out = _answer(eng, condition, **asked)
    rows = [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]
    return {
        (r["location"], r["condition"].rsplit("edition)", 1)[1].lstrip(", "), r["measure"]): r["value"]
        for r in rows
    }


@pytest.mark.parametrize("source", [NEW, OLD])
def test_the_sti_checks_run_and_pass_on_tables_that_add_up(sti_editions: Engine, source: str) -> None:
    quality = quality_of(sti_editions, source, fixture_records(source))
    assert not quality.rule_errors and not quality.never_ran
    assert [r["test"] for r in quality.results if r.get("status") != "pass"] == []


@pytest.mark.parametrize("source", [NEW, OLD])
def test_every_sti_label_rule_reads_a_line_of_the_fixtures(sti_editions: Engine, source: str) -> None:
    assert unread_label_rules(sti_editions, source) == set()


def test_a_plain_question_reads_everyone_with_mdhhs_own_rate(sti_editions: Engine) -> None:
    got = _sti_values(sti_editions)
    assert set(got) == {("Michigan", "", "cases"), ("Michigan", "", "rate")}


def test_all_is_never_listed_as_one_group_and_sex_is_said_to_come_by_race(sti_editions: Engine) -> None:
    got = _sti_values(sti_editions, f"{PS} by sex")
    assert set(got) == {("Michigan", "", "cases"), ("Michigan", "", "rate")}
    notes = " ".join(_answer(sti_editions, f"{PS} by sex")["notes"])
    assert "no total by sex" in notes
    by_race = {g for _, g, _ in _sti_values(sti_editions, f"{PS} by race")}
    assert "All" not in by_race and "Black/AA Male" in by_race


@pytest.mark.parametrize(
    ("asked", "groups"),
    [
        ({"race_ethnicity": "Black"}, {"Black/AA Female", "Black/AA Male"}),
        ({"race_ethnicity": "Black", "sex": "men"}, {"Male, Black/AA Male"}),
        ({"race_ethnicity": "White", "sex": "women"}, {"Female, White Female"}),
        ({"age_group": "30-39"}, {"ages 30-39 years"}),
    ],
)
def test_race_sex_and_age_are_read_from_mdhhs_own_rows(
    sti_editions: Engine, asked: dict[str, str], groups: set[str]
) -> None:
    assert {g for _, g, _ in _sti_values(sti_editions, **asked)} == groups


@pytest.mark.parametrize(
    ("asked", "held"),
    [({"age_group": "65+"}, "60+ years"), ({"race_ethnicity": "Arab"}, "Asian/NH/PI Female")],
)
def test_a_group_the_report_does_not_use_names_the_groups_it_holds(
    sti_editions: Engine, asked: dict[str, str], held: str
) -> None:
    notes = " ".join(_answer(sti_editions, **asked)["notes"])
    assert "NOT EXACTLY WHAT WAS ASKED" in notes and held in notes


def test_exposure_groups_are_counts_only_and_answer_only_when_asked(sti_editions: Engine) -> None:
    got = _sti_values(sti_editions, f"{PS}: men who have sex with men")
    assert [measure for _, _, measure in got] == ["cases"]
    assert set(_sti_values(sti_editions)) == {("Michigan", "", "cases"), ("Michigan", "", "rate")}


@pytest.mark.parametrize(
    ("asked", "place"),
    [
        ("Detroit", JURISDICTION),
        ("Wayne County excluding Detroit", "Wayne County outside the Detroit Health Department jurisdiction"),
        ("Kent County", "Kent County"),
        ("District 4", "District 4 health department"),
        ("Barry-Eaton", "Barry-Eaton health department"),
    ],
)
def test_health_departments_answer_by_name(sti_editions: Engine, asked: str, place: str) -> None:
    got = _sti_values(sti_editions, "Gonorrhea", locations=[asked])
    assert {p for p, _, _ in got} == {place}


def test_detroit_says_it_is_more_than_the_city(sti_editions: Engine) -> None:
    out = _answer(sti_editions, locations=["Detroit"])
    assert "Hamtramck" in json.dumps(out["rows"]) + json.dumps(out["notes"])


def test_the_earlier_sti_edition_answers_only_when_it_is_named(sti_editions: Engine) -> None:
    plain = _answer(sti_editions, source_id=None)
    old = _answer(sti_editions, source_id=OLD)

    def said(out: dict[str, Any]) -> set[tuple[str, float]]:
        rows = [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]
        return {(r["source_id"], r["value"]) for r in rows if r["measure"] == "cases"}

    assert [s for s, _ in said(plain)] == [NEW]
    ((source, older),) = said(old)
    ((_, newer),) = said(plain)
    assert source == OLD and older > newer
    msm = _answer(sti_editions, f"{PS}: men who have sex with men", source_id=None)
    assert {dict(zip(msm["columns"], r, strict=True))["source_id"] for r in msm["rows"]} == {NEW}


def test_race_groups_are_compared_with_mdhhs_own_sti_rates(sti_editions: Engine) -> None:
    rows = compared_by_race(sti_editions, NEW, PS, "Black/AA Male", "White Male")
    assert any(str(r[0]).startswith("ratio") for r in rows)


@pytest.mark.parametrize(
    "question",
    [
        "syphilis trends in Michigan over the years, by age, race, gender",
        "chlamydia in Michigan by local health department",
        "gonorrhea among Black men in Michigan",
    ],
)
def test_michigan_sti_questions_are_sent_here(sti_editions: Engine, question: str) -> None:
    can = suggested(sti_editions, question)
    assert can[NEW] == "yes" and can.get(OLD) != "yes"


@pytest.mark.parametrize(
    ("asked", "stages"),
    [
        ("syphilis MSM", 2),
        ("syphilis PWID", 2),
        ("latent syphilis MSM", 1),
    ],
)
def test_syphilis_beside_an_exposure_abbreviation_reaches_that_group(
    sti_editions: Engine, asked: str, stages: int
) -> None:
    found = tools.series_for(sti_editions.registry, asked, source_id=NEW)
    assert len(found) == stages
    assert all(":" in s.condition for _, s in found)


@pytest.mark.parametrize(
    ("group_by", "group", "other_group"),
    [("race", "Black", "White"), ("race_ethnicity", "Black", "White"), ("sex", "Male", "Female")],
)
def test_a_comparison_by_a_split_the_report_prints_joined_names_its_groups(
    sti_editions: Engine, group_by: str, group: str, other_group: str
) -> None:
    got = analysis.compare_rates(
        sti_editions.registry, sti_editions, condition=PS, location="Michigan", year=2024, group_by=group_by,
        group=group, other_group=other_group, source_id=NEW, fmt="json",
    )  # fmt: skip
    assert isinstance(got, dict)
    assert got["rows"] == []
    first = got["notes"][0]
    assert "group_by='race'" in first and "'Black/AA Female'" in first and "'White Male'" in first
    assert not any(n.startswith("No published figures") for n in got["notes"])
    assert ("no total by sex" in first) == (group_by == "sex")


def _flags(eng: Engine, source: str, place: str, year: int) -> dict[str, str]:
    """Each measure's flag cell for a place's gonorrhea figures."""
    out = _answer(eng, "Gonorrhea", year=year, locations=[place], source_id=source)
    rows = [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]
    return {r["measure"]: r.get("flag") or "" for r in rows}


def test_a_district_answer_names_the_counties_it_serves_beside_mdhhs_change_statement(
    sti_editions: Engine,
) -> None:
    said = _flags(sti_editions, NEW, "District 4", 2024)
    assert set(said) == {"cases", "rate"}
    assert all("Alpena, Cheboygan, Montmorency and Presque Isle counties" in f for f in said.values())
    assert any(
        "average annual percent change" in f for f in _flags(sti_editions, NEW, "Michigan", 2024).values()
    )
    together = _flags(sti_editions, NEW, "Detroit", 2024)["cases"]
    assert "Hamtramck" in together


def test_the_figure_that_looks_mistaken_says_so_on_its_count_and_its_rate(sti_editions: Engine) -> None:
    said = _flags(sti_editions, OLD, "Grand Traverse County", 2018)
    assert set(said) == {"cases", "rate"} and all("looks mistaken" in f for f in said.values())
    assert not any("looks mistaken" in f for f in _flags(sti_editions, OLD, "Kent County", 2018).values())


@pytest.mark.parametrize("source", [NEW, OLD])
def test_a_table_block_that_is_not_read_fails_the_checks(sti_editions: Engine, source: str) -> None:
    records = [
        r
        for r in fixture_records(source)
        if not (r["row_label"] == "Michigan Total" and r["table_title"].endswith("Gonorrhea"))
    ]
    quality = quality_of(sti_editions, source, records)
    assert any(
        "michigan_totals_every_year" in r["test"] for r in quality.results if r.get("status") != "pass"
    )


def test_the_label_rules_write_what_each_line_stands_for(sti_editions: Engine) -> None:
    got = labels_written(sti_editions, NEW)
    assert got["Multi/Other Female Multi/Other Female"] == (
        "Michigan", "Female", "Multi/Other Female", "All", "All",
    )  # fmt: skip
    assert got["District 24 District 2"] == ("District 2 health department", "All", "All", "All", "All")
    assert got["30-39 years"] == ("Michigan", "All", "All", "30-39 years", "All")
    assert got["PWID (People who inject drugs)"][1] == "All"
    assert got["MSM (Men who have sex with men)"][1] == "Male"


@pytest.mark.parametrize("source", [NEW, OLD])
def test_a_split_by_sex_alone_is_not_offered_but_sex_within_race_is(
    sti_editions: Engine, source: str
) -> None:
    out = tools.suggest_datasets(
        sti_editions.registry, "gonorrhea in Michigan by sex", engine=sti_editions, fmt="json"
    )
    assert isinstance(out, dict)
    row = next(r for r in out["rows"] if r[0] == source)
    assert row[1] == "no" and "only within each race and ethnicity group" in row[2]
    assert suggested(sti_editions, "gonorrhea among Black men in Michigan")[NEW] == "yes"


@pytest.mark.parametrize("source", ["mdhhs_sti_trends_2015_2024", "mdhhs_hiv_trends_2015_2024"])
def test_the_question_the_earlier_edition_says_to_ask_shows_the_group(tmp_path: Path, source: str) -> None:
    eng = private_engine(tmp_path, source)
    condition = PS if "sti" in source else "HIV"
    ask = {"condition": condition, "locations": ["Michigan"], "year_start": 2024, "year_end": 2024}
    out = tools.get_series(eng.registry, eng, source_id=source, fmt="json", **ask)
    assert isinstance(out, dict)
    hints = [q for n in out["notes"] for q in re.findall(r"ask for '([^']+)'", n)]
    assert hints
    for hint in hints:
        got = tools.get_series(eng.registry, eng, source_id=source, fmt="json", **ask | {"condition": hint})
        assert isinstance(got, dict)
        named = {r[got["columns"].index("condition")] for r in got["rows"]}
        assert named and named != {r[out["columns"].index("condition")] for r in out["rows"]}, hint
