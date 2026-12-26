"""The DOI-abstract contracts' own quality rules fail on a synthetic bad row and pass a good one."""

from __future__ import annotations

import re
from typing import Any

import duckdb
import pytest

from health_data_registry import doi_harvest, private, tools
from health_data_registry.registry import load_registry

REGISTRY = load_registry()
MEETINGS = ("stjude", "ipasc", "stihiv", "bashh", "hivglasgow", "chest", "ats", "asn", "acc", "aha")
GOOD = "A synthetic abstract body. " * 12


def _rules(source: str) -> dict[str, str]:
    props = REGISTRY.get(f"{source}_abstracts").contract.raw["schema"][0]["properties"]
    return {r["id"]: r["query"] for p in props for r in p.get("quality") or []}


def _count(query: str, row: dict[str, Any]) -> int:
    con = duckdb.connect()
    con.execute("CREATE TABLE t (conference VARCHAR, year INTEGER, title VARCHAR, abstract_text VARCHAR)")
    con.execute("INSERT INTO t VALUES (?, ?, ?, ?)", list(row.values()))
    got = con.execute(query.replace("{object}", "t")).fetchone()
    assert got is not None
    return int(got[0])


def _good(source: str) -> dict[str, Any]:
    ds = REGISTRY.get(f"{source}_abstracts")
    year = ds.entry.source.supplements[0].year
    name = ds.entry.source.conference_name
    return {"conference": name, "year": year, "title": "Introduction of a new test", "text": GOOD}


@pytest.mark.parametrize("source", MEETINGS)
@pytest.mark.parametrize(
    ("rule", "column", "bad"),
    [
        ("conference_is_this_meeting", "conference", "Another Meeting"),
        ("year_is_catalogued", "year", 1999),
        ("title_is_not_front_matter", "title", "Introduction"),
        ("title_is_not_front_matter", "title", "Abstracts of the 9th Congress"),
        ("title_is_not_front_matter", "title", "This abstract has been withdrawn"),
        ("abstract_text_is_an_abstract", "text", "This article has been retracted."),
    ],
)
def test_each_meeting_rule_can_fail(source: str, rule: str, column: str, bad: Any) -> None:
    query = _rules(source)[rule]
    assert _count(query, _good(source)) == 0
    assert _count(query, {**_good(source), column: bad}) == 1


def test_a_numbered_aha_abstract_about_conferences_is_not_front_matter() -> None:
    row = {**_good("aha"), "title": "Abstract 4358099: Cardiology Conferences Have a Higher Research Yield"}
    assert _count(_rules("aha")["title_is_not_front_matter"], row) == 0


@pytest.mark.parametrize("source", MEETINGS)
def test_each_meeting_lists_exactly_its_catalogued_years(source: str) -> None:
    listed = re.search(r"year NOT IN \(([0-9, ]+)\)", _rules(source)["year_is_catalogued"])
    assert listed is not None
    catalogued = {s.year for s in REGISTRY.get(f"{source}_abstracts").entry.source.supplements}
    assert {int(y) for y in listed[1].split(",")} == catalogued


def test_a_title_listed_twice_in_a_year_is_flagged() -> None:
    query = _rules("icid")["one_title_per_year"]
    con = duckdb.connect()
    con.execute("CREATE TABLE t (year INTEGER, title VARCHAR)")
    con.execute("INSERT INTO t VALUES (2020, 'A study'), (2024, 'A study')")
    assert con.execute(query.replace("{object}", "t")).fetchone() == (0,)
    con.execute("INSERT INTO t VALUES (2020, 'a study')")
    assert con.execute(query.replace("{object}", "t")).fetchone() == (1,)


def test_a_declared_placeholder_tags_nothing_and_an_abstract_does() -> None:
    sup = next(s for s in REGISTRY.get("hivglasgow_abstracts").entry.source.supplements if s.year == 2010)
    line = (
        "7\u201011 November 2010, Tenth International Congress on Drug Therapy in HIV Infection, Glasgow, UK"
    )
    assert doi_harvest.taggable(sup, line) is None
    assert doi_harvest.taggable(sup, GOOD) == GOOD


@pytest.mark.parametrize("rule", ["title_is_not_front_matter", "abstract_text_is_an_abstract"])
def test_icid_rules_can_fail(rule: str) -> None:
    query = _rules("icid")[rule]
    row = {"conference": "x", "year": 2020, "title": "A study", "text": GOOD}
    assert _count(query, row) == 0
    assert _count(query, {**row, "title": "Author Index", "text": "Cut short."}) == 1


@pytest.mark.parametrize(
    ("asked", "source"),
    [
        ("St. Jude/PIDS", "stjude"), ("pediatric antimicrobial stewardship", "ipasc"), ("ISSTDR", "stihiv"),
        ("BASHH", "bashh"), ("HIV Glasgow", "hivglasgow"),
        ("CHEST Annual Meeting", "chest"),
        ("ATS", "ats"),
        ("Kidney Week", "asn"),
        ("ACC", "acc"),
        ("AHA", "aha"),
    ],
)  # fmt: skip
def test_a_meeting_is_found_by_the_name_people_use(asked: str, source: str) -> None:
    meetings, _ = tools._meetings_named(REGISTRY, f"{asked} abstracts on RSV")
    ds = REGISTRY.get(f"{source}_abstracts")
    assert meetings == [tools._meeting_of(ds)]
    assert tools._norm_words(asked) in tools._conference_names(ds)


@pytest.mark.parametrize(
    "question",
    [
        "Has American Thoracic Society guidance changed tuberculosis cases in Ohio in 2023?",
        "How many severe pneumonia cases by ATS criteria in Michigan in 2024?",
        "Did the ACC/AHA criteria change endocarditis deaths in Michigan?",
        "How many chest infections in Michigan?",
    ],
)
def test_a_societys_criteria_in_a_data_question_name_no_meeting(question: str) -> None:
    assert tools._meetings_named(REGISTRY, question) == ([], [])


def test_a_societys_initials_name_its_meeting_in_a_literature_question() -> None:
    meetings, _ = tools._meetings_named(REGISTRY, "Has this been presented at ATS or AHA?")
    assert meetings == ["ATS International Conference", "AHA Scientific Sessions"]


@pytest.mark.parametrize("source", ("chest", "ats", "asn", "acc", "aha"))
def test_a_kept_row_is_dated_by_the_listing_that_last_held_it(source: str) -> None:
    query = _rules(source)["last_listed_at_is_retrieved_at"]
    con = duckdb.connect()
    con.execute("CREATE TABLE t (retrieved_at VARCHAR, last_listed_at VARCHAR)")
    con.execute(
        "INSERT INTO t VALUES ('2026-12-01T00:00:00+00:00', NULL), ('2026-12-01T00:00:00+00:00', '2026-12-01T00:00:00+00:00')"
    )
    assert con.execute(query.replace("{object}", "t")).fetchone() == (0,)
    con.execute("INSERT INTO t VALUES ('2026-12-01T00:00:00+00:00', '2026-12-02T00:00:00+00:00')")
    assert con.execute(query.replace("{object}", "t")).fetchone() == (1,)


def _served(source: str, title: str) -> bool:
    entry = REGISTRY.get(f"{source}_abstracts").entry
    return bool(private.served_rows(entry, [{"title": title, "abstract_text": None}]))


# What each contract's purpose and example questions name, served by the meeting's own infection tags.
@pytest.mark.parametrize(
    ("source", "title"),
    [
        ("acc", "A rare case of Streptococcus gordonii endocarditis"),
        ("aha", "Outcomes of prosthetic valve endocarditis"),
        ("acc", "Viral myocarditis with cardiogenic shock"),
        ("chest", "A case of empyema after biopsy"),
        ("chest", "Lung abscess after aspiration"),
        ("ats", "Nontuberculous mycobacteria in bronchiectasis"),
        ("ats", "Fungal pneumonia in a transplant recipient"),
        ("asn", "Peritonitis with an unusual organism in peritoneal dialysis"),
    ],
)
def test_a_claim_a_contract_makes_is_one_the_meeting_serves(source: str, title: str) -> None:
    assert _served(source, title)


@pytest.mark.parametrize(
    ("source", "title"),
    [
        ("aha", "Gene delivery with an adeno-associated viral vector"),
        ("aha", "A phonocardiogram model for heart failure"),
        ("asn", "Gut bacteria and uremic toxins"),
        ("asn", "BK virus nephropathy after transplant"),
        ("acc", "Fibrosing mediastinitis with pulmonary stenosis"),
    ],
)
def test_a_tag_left_out_for_false_matches_selects_nothing(source: str, title: str) -> None:
    assert not _served(source, title)
