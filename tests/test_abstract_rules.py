"""The DOI-abstract contracts' own quality rules fail on a synthetic bad row and pass a good one."""

from __future__ import annotations

from typing import Any

import duckdb
import pytest

from health_data_registry.registry import load_registry

REGISTRY = load_registry()
MEETINGS = ("stjude", "ipasc", "stihiv", "bashh", "hivglasgow")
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
        ("abstract_text_is_an_abstract", "text", "This article has been retracted."),
    ],
)
def test_each_meeting_rule_can_fail(source: str, rule: str, column: str, bad: Any) -> None:
    query = _rules(source)[rule]
    assert _count(query, _good(source)) == 0
    assert _count(query, {**_good(source), column: bad}) == 1


@pytest.mark.parametrize("source", MEETINGS)
def test_each_meeting_lists_exactly_its_catalogued_years(source: str) -> None:
    query = _rules(source)["year_is_catalogued"]
    for sup in REGISTRY.get(f"{source}_abstracts").entry.source.supplements:
        assert _count(query, {**_good(source), "year": sup.year}) == 0


@pytest.mark.parametrize("rule", ["title_is_not_front_matter", "abstract_text_is_an_abstract"])
def test_icid_rules_can_fail(rule: str) -> None:
    query = _rules("icid")[rule]
    row = {"conference": "x", "year": 2020, "title": "A study", "text": GOOD}
    assert _count(query, row) == 0
    assert _count(query, {**row, "title": "Author Index", "text": "Cut short."}) == 1
