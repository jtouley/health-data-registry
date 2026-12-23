"""Live contract test for cdc_fluview_ilinet (CDC's ILINet, from FluView Interactive's download, gis.cdc.gov).

Sends the catalog's three declared request bodies (ADR 0021) at test time through the crawler's own getter, the way
a refresh sends them, reads each zip's one member through the adapter, writes nothing to disk, and checks the
contract's structural facts: the header, one row per place and week, the three place types, numbers or X in the
value columns, the empty age cells of HHS region rows, and state rows starting with the 2010-11 season.
"""

from __future__ import annotations

import re
from collections import Counter

import pytest

from health_data_registry.adapters import DOCUMENT_FIELDS, pages
from health_data_registry.crawl import fetcher, shared_robots
from health_data_registry.registry import load_registry
from tests.integration import _live

DS = "cdc_fluview_ilinet"
pytestmark = pytest.mark.network

HEADER = [
    "REGION TYPE", "REGION", "YEAR", "WEEK", "% WEIGHTED ILI", "%UNWEIGHTED ILI", "AGE 0-4", "AGE 25-49",
    "AGE 25-64", "AGE 5-24", "AGE 50-64", "AGE 65", "ILITOTAL", "NUM. OF PROVIDERS", "TOTAL PATIENTS",
]  # fmt: skip
VALUES = HEADER[4:]
KEY = ("REGION TYPE", "REGION", "YEAR", "WEEK")
NUMBER = re.compile(r"\d+(\.\d+)?")

Pages = list[tuple[str | None, list[dict[str, str]]]]


@pytest.fixture(scope="module")
def answers() -> Pages:
    """Each declared body's answer, read the way a refresh reads it: the catalog's own host, over HTTPS, through
    the polite getter, which alone sends the declared bodies."""
    reg = load_registry()
    entry = reg.get(DS).entry
    got = list(pages(entry, fetcher(reg, None, robots=shared_robots(reg))))
    assert [p.fetch.request_index for p in got] == [0, 1, 2]
    assert {p.fetch.method for p in got} == {"POST"}
    return [
        (
            p.fetch.request_sha256,
            [{k: str(v) for k, v in r.items() if k not in DOCUMENT_FIELDS} for r in p.records],
        )
        for p in got
    ]


def _all(answers: Pages) -> list[dict[str, str]]:
    return [r for _sha, rows in answers for r in rows]


def test_contract_fields_are_served(answers: Pages) -> None:
    rows = _all(answers)
    assert list(rows[0]) == HEADER
    _cat, con, _sem = _live.load(DS)
    # The adapter's provenance fields, and week_end, which staging makes (mmwr_week_ending) and the next test checks.
    added = {*DOCUMENT_FIELDS, "week_end"}
    # Structure is checked on rows that have a number in every value column; X and empty cells next.
    full = [{**r, **dict.fromkeys(added, "x")} for r in rows if all(NUMBER.fullmatch(r[v]) for v in VALUES)]
    assert full
    _live.check_structure(con, full, set(HEADER) | added)


def test_each_body_answers_one_place_type(answers: Pages) -> None:
    types = [{r["REGION TYPE"] for r in rows} for _sha, rows in answers]
    assert types == [{"National"}, {"HHS Regions"}, {"States"}]
    national, hhs, _states = (rows for _sha, rows in answers)
    assert {r["REGION"] for r in national} == {"X"}  # CDC writes X as the national row's place
    assert {r["REGION"] for r in hhs} == {f"Region {n}" for n in range(1, 11)}


def test_one_row_per_place_and_week(answers: Pages) -> None:
    keys = Counter(tuple(r[k] for k in KEY) for r in _all(answers))
    assert max(keys.values()) == 1


def test_every_value_is_a_number_x_or_empty(answers: Pages) -> None:
    texts = {r[v].strip() for r in _all(answers) for v in VALUES}
    assert {t for t in texts if not NUMBER.fullmatch(t)} <= {"X", ""}
    pct = [float(r[v]) for r in _all(answers) for v in VALUES[:2] if NUMBER.fullmatch(r[v])]
    assert all(0 <= p <= 100 for p in pct)


def test_only_hhs_region_rows_have_empty_cells(answers: Pages) -> None:
    empty = {r["REGION TYPE"] for r in _all(answers) for v in VALUES if r[v].strip() == ""}
    assert empty <= {"HHS Regions"}, empty


def test_weeks_are_mmwr_weeks_and_state_rows_start_in_2010_11(answers: Pages) -> None:
    rows = _all(answers)
    assert all(1 <= int(r["WEEK"]) <= 53 for r in rows)
    states = [(int(r["YEAR"]), int(r["WEEK"])) for r in rows if r["REGION TYPE"] == "States"]
    assert min(states) == (2010, 40)  # the first season FluView marks as having state data
    national = [(int(r["YEAR"]), int(r["WEEK"])) for r in rows if r["REGION TYPE"] == "National"]
    assert min(national) == (1997, 40)


def test_the_mmwr_calendar_has_the_weeks_ilinet_publishes(answers: Pages) -> None:
    """#666: the calendar model (transform/models/reference/mmwr_calendar.sql) gives each MMWR year the number of
    weeks CDC's own ILINet rows run to (week 53 in 1997, 2003, 2008, 2014, 2020 and 2025), from 1997 to the last
    complete year, so a rule change that shifts a week fails against the publisher's table, not only the rule."""
    from datetime import date

    from tests.mmwr_helpers import mmwr_weeks

    national = [r for _sha, rows in answers for r in rows if r["REGION TYPE"] == "National"]
    last: dict[int, int] = {}
    for r in national:
        last[int(r["YEAR"])] = max(last.get(int(r["YEAR"]), 0), int(r["WEEK"]))
    complete = [y for y in sorted(last) if y < date.today().year]
    calendar = Counter(year for year, *_ in mmwr_weeks(complete[0], complete[-1]))
    assert {y: last[y] for y in complete} == {y: calendar[y] for y in complete}


def test_ili_visits_are_among_all_visits(answers: Pages) -> None:
    both = [r for r in _all(answers) if r["ILITOTAL"].isdigit() and r["TOTAL PATIENTS"].isdigit()]
    assert both and all(int(r["ILITOTAL"]) <= int(r["TOTAL PATIENTS"]) for r in both)


def test_every_published_week_gets_its_saturday(answers: Pages) -> None:
    """The staging step that dates each week (mmwr_week_ending, as the catalog configures it) dates every row CDC
    sends. A whole-number YEAR and WEEK that name no real MMWR week would leave week_end empty: the row is kept,
    undated, and the contract's week_end_present rule warns. A YEAR or WEEK that isn't a whole number would stop the
    build at staging's typing (mmwr_year and mmwr_week are required integers)."""
    import duckdb

    from health_data_registry.adapters.extensions import mmwr_week_ending as mwe

    entry = load_registry().get(DS).entry
    (use,) = [u for u in entry.source.extensions if u.name == "mmwr_week_ending"]
    step = mwe.staging(mwe.Args.model_validate(use.args), "raw", ["YEAR", "WEEK"])
    con = duckdb.connect()
    con.execute('CREATE TABLE raw ("YEAR" VARCHAR, "WEEK" VARCHAR)')
    con.executemany("INSERT INTO raw VALUES (?, ?)", sorted({(r["YEAR"], r["WEEK"]) for r in _all(answers)}))
    undated = con.execute(f"SELECT count(*) FROM {step.sql} WHERE week_end IS NULL").fetchone()
    assert undated == (0,)
