"""MDHHS's Annual Review of STI Trends tables (mdhhs_sti_trends, and the edition before it) through the real catalog
and tools, read from a private store of made-up rows in the report's layout (hard rule 5; the terms forbid copying).

The earlier edition's made-up counts are twice the newer one's, so an answer that mixed the two would show.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from health_data_registry import analysis, tools
from health_data_registry.query import Engine
from tests.mdhhs_pdf_helpers import (
    compared_by_race,
    fixture_records,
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
