"""eval/numbers.py: numeric tokens, response tables and pools, and the derivation search, on made-up text."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
import yaml

from eval.numbers import (
    ALLOWED_DERIVATIONS,
    FORBIDDEN_DERIVATIONS,
    MAX_NAMED,
    SEPARATE_SUBAREAS,
    Derivation,
    SumCounter,
    column_kind,
    dates,
    find_derivation,
    is_aggregate,
    period_key,
    place_named,
    pools,
    rounds_to,
    subarea_pair,
    tables,
    tokens,
)
from health_data_registry import geo
from health_data_registry.registry import label_key

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("310 cases", [("310", "value", False, True)]),
        ("1,234,567 cases", [("1,234,567", "value", False, True)]),
        ("12.5% of isolates", [("12.5", "value", True, False)]),
        ("12.5 percent", [("12.5", "value", True, False)]),
        ("in 2024", [("2024", "year", False, False)]),
        ("2024 cases", [("2024", "value", False, True)]),
        ("In 2024 cases rose", [("2024", "year", False, True)]),
        ("from 2023 the publisher reports", [("2023", "year", False, False)]),
        ("2,024 people", [("2,024", "value", False, True)]),
        ("1899 here", [("1899", "value", False, False)]),
        ("2101 here", [("2101", "value", False, False)]),
        ("1900 and 2100", [("1900", "year", False, False), ("2100", "year", False, False)]),
        ("week 45", [("45", "time", False, False)]),
        ("Years: 2011-2022.", [("2011", "year", False, False), ("2022", "year", False, False)]),
        ("the 2025-26 season", [("2025", "year", False, False)]),
        ("the 2025\u201326 season", [("2025", "year", False, False)]),
        ("week ending November 21, 2026", [("2026", "year", False, False)]),
        ("Nov 28, 2026", [("2026", "year", False, False)]),
        ("28 Nov 2026", [("2026", "year", False, False)]),
        ("21st Feb. 2026: 310 cases", [("2026", "year", False, False), ("310", "value", False, True)]),
        ("May 3 cases", [("3", "value", False, True)]),  # no year: not read as a date
        ("Nov 32, 2026", [("32", "value", False, False), ("2026", "year", False, False)]),
        ("aged 65", [("65", "time", False, False)]),
        ("per 100,000", [("100,000", "denominator", False, False)]),
        ("H5N1 v3.2 0.1.0 5huc 20261124T22 2026-11-24 22:01", [("2026", "year", False, False)]),
        ("", []),
    ],
)
def test_tokens_kinds_and_precision(text: str, want: list[tuple[str, str, bool, bool]]) -> None:
    # Act
    got = tokens(text)
    # Assert
    assert [(t.text, t.kind, t.percent, t.count_context) for t in got] == want


def test_tokens_value_and_decimals() -> None:
    # Act
    (tok,) = tokens("rate 1,234.50 here")
    # Assert
    assert (tok.value, tok.decimals, tok.plain) == (Decimal("1234.50"), 2, "1234.50")


@pytest.mark.parametrize(
    ("value", "decimals", "target", "want"),
    [
        (Decimal("2.337"), 2, Decimal("2.34"), True),
        (Decimal("2.335"), 2, Decimal("2.34"), True),
        (Decimal("2.3449"), 2, Decimal("2.34"), True),
        (Decimal("2.346"), 2, Decimal("2.34"), False),
        (Decimal("116"), 1, Decimal("116.0"), True),
        (Decimal("116.4"), 0, Decimal("116"), True),
        (Decimal("116.6"), 0, Decimal("116"), False),
        (Decimal("310"), 0, Decimal("311"), False),
    ],
)
def test_rounds_to_precision_shown(value: Decimal, decimals: int, target: Decimal, want: bool) -> None:
    # Act / Assert
    assert rounds_to(value, decimals, target) is want


@pytest.mark.parametrize(
    ("name", "kind"),
    [
        ("year", "time"), ("last_week", "time"), ("states", "place"), ("location", "place"), ("label", "series"),
        ("observation_type", "series"), ("ytd_cases", "running"), ("m3", "running"), ("m2", "maximum"),
        ("max_week", "maximum"), ("rate", "rate"), ("pct_resistant", "rate"), ("value", "count"), ("m1", "count"),
        ("weekly_cases", "count"), ("flag", "other"),
    ],
)  # fmt: skip
def test_column_kind_from_name(name: str, kind: str) -> None:
    # Act / Assert
    assert column_kind(name) == kind


def test_tables_read_csv_blocks_between_comments() -> None:
    # Arrange
    response = 'location,year,value\nToyland,2024,310\n"Toy, land",2023,"1,234"\n\n# note 52\nbad,line\nx,y\n'
    # Act
    got = tables(response)
    # Assert
    assert got[0].header == ("location", "year", "value")
    assert got[0].rows == (("Toyland", "2024", "310"), ("Toy, land", "2023", "1,234"))
    assert got[0].span == (0, 3)
    assert got[1].header == ("bad", "line")


def test_tables_skip_prose_with_commas() -> None:
    # Act / Assert
    assert tables("Places: nation, region, state.\nYears: 2022-present, weekly.") == []


def test_pools_split_values_from_times_and_args() -> None:
    # Arrange
    response = (
        "location,year,week,value,status\nToyland,2024,52,310,provisional through week 51\n# 12.5% share\n"
    )
    # Act
    got = pools([response], ['{"year_start": 2019}'])
    # Assert
    assert got.values == {Decimal(310), Decimal("12.5")}
    assert got.percents == {Decimal("12.5")}
    assert got.times == {Decimal(2024), Decimal(52), Decimal(51), Decimal(2019)}
    assert Decimal(2019) not in got.response_times
    assert got.has_any(Decimal(2019)) and not got.has_any(Decimal(7))


@pytest.mark.parametrize(
    ("place", "aggregate"),
    [
        ("TOTAL", True), ("US RESIDENTS", True), ("U.S. Residents", True), ("US TERRITORIES", True),
        ("New England", True), ("PACIFIC", True), ("United States", True), ("Michigan", False),
        ("New York City", False), ("Non-U.S. Residents", False),
    ],
)  # fmt: skip
def test_is_aggregate_knows_total_rows(place: str, aggregate: bool) -> None:
    # Act / Assert
    assert is_aggregate(place) is aggregate


@pytest.mark.parametrize(
    ("places", "mixed"),
    [
        (["NEW YORK", "NEW YORK CITY"], True),
        (["New York", "N.Y.C."], True),
        (["New York"], False),
        (["New York (excluding New York City)", "New York City"], True),
        (["New York (excluding New York City)"], False),
        ([], False),
    ],
)
def test_subarea_pair(places: list[str], mixed: bool) -> None:
    # Act / Assert
    assert subarea_pair(places) is mixed


def test_derivation_lists_name_the_rubric_rules() -> None:
    # Act / Assert
    assert set(ALLOWED_DERIVATIONS) == {"sum_across_weeks", "sum_across_places"}
    assert Derivation("sum_across_weeks").allowed
    assert not any(Derivation(name).allowed for name in FORBIDDEN_DERIVATIONS)


def _place_name(label: str, renamed: dict[str, str]) -> str:
    """A partialPlaces label as the read path reads it: a renamed label (e.g. a footnote marker after the name) as
    the label it continues, then the place's own name where geo knows it."""
    by_key = {label_key(a): b for a, b in renamed.items()}
    label = by_key.get(label_key(label), label)
    place = geo.place(label)
    return (place.name if place else label).lower()


def test_separate_subareas_match_the_contracts_partial_places() -> None:
    # Arrange: every partialPlaces entry in a contract must have its sub-area here.
    parents: set[str] = set()
    for path in (ROOT / "contracts").glob("*.odcs.yaml"):
        doc = yaml.safe_load(path.read_text())
        for obj in doc.get("schema", []):
            for prop in obj.get("properties", []):
                custom = {c.get("property"): c.get("value") for c in prop.get("customProperties", [])}
                renamed = custom.get("renamedLabels") or {}
                parents |= {_place_name(k, renamed) for k in custom.get("partialPlaces") or {} if k != "*"}
    # Act / Assert
    assert parents
    assert parents <= {parent for _, parent in SEPARATE_SUBAREAS}


# ---------------------------------------------------------------------------------------------------------
# Fix round of PR 25: signs, ranges, numeric week order and the place-sum limit


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("a -35% change", [("-35", Decimal(-35), "value")]),
        ("(-4.2) points", [("-4.2", Decimal("-4.2"), "value")]),
        ("between 120-150 cases", [("120", Decimal(120), "value"), ("150", Decimal(150), "value")]),
        ("120 – 150", [("120", Decimal(120), "value"), ("150", Decimal(150), "value")]),
        ("3/10 places", [("3", Decimal(3), "value"), ("10", Decimal(10), "value")]),
        ("weeks 9-11", [("9", Decimal(9), "time"), ("11", Decimal(11), "time")]),
        ("week 9 to 11", [("9", Decimal(9), "time"), ("11", Decimal(11), "time")]),
        ("2022-2023", [("2022", Decimal(2022), "year"), ("2023", Decimal(2023), "year")]),
        ("-2024 x", [("-2024", Decimal(-2024), "value")]),
        ("COVID-19 had 5", [("5", Decimal(5), "value")]),
        ("a-35 b", []),
        ("2026-11-24", [("2026", Decimal(2026), "year")]),
        ("the 2025-26 season", [("2025", Decimal(2025), "year")]),
        ("- 12 in a list", [("12", Decimal(12), "value")]),
    ],
)
def test_tokens_read_signs_and_both_ends_of_ranges(text: str, want: list[tuple[str, Decimal, str]]) -> None:
    # Act / Assert
    assert [(t.text, t.value, t.kind) for t in tokens(text)] == want


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("from 2023 the publisher reports", "year"),  # rule on its own: "reports" is not a count word
        ("2023 the publisher reports cases", "year"),  # the count word is three words away
        ("2023 reported cases", "value"),  # one word away: a count
        ("2022-2023", "year"),  # rule on its own: the second year of a range
    ],
)
def test_rule_14_tokeniser_rules_each_on_their_own(text: str, want: str) -> None:
    # Act / Assert
    assert tokens(text)[-1].kind == want


def test_period_key_orders_weeks_numerically() -> None:
    # Arrange
    periods = [("2024", "10"), ("2024", "9"), ("2024", "x"), ("2023", "52"), ("2024", "")]
    # Act
    got = sorted(periods, key=period_key)
    # Assert
    assert got == [("2023", "52"), ("2024", "9"), ("2024", "10"), ("2024", ""), ("2024", "x")]


@pytest.mark.parametrize(
    ("place", "text", "named"),
    [
        ("Toyland", "toyland had 3", True),
        ("Toy", "Toyland had 3", False),
        ("", "anything", False),
        ("New York", '{"locations": ["New York"]}', True),
    ],
)
def test_place_named_whole_words(place: str, text: str, named: bool) -> None:
    # Act / Assert
    assert place_named(place, text) is named


def _table(places: list[str], values: list[int]) -> str:
    return "location,year,cases\n" + "".join(f"{p},2024,{v}\n" for p, v in zip(places, values, strict=True))


def test_place_sums_over_named_subsets_only() -> None:
    # Arrange: A + C = 11 is not a run of rows; it passes only when both are named.
    response = _table(["Aland", "Bland", "Cland", "Dland"], [1, 20, 10, 300])
    (tok,) = tokens("11")
    # Act
    unnamed = find_derivation(tok, [response])
    named = find_derivation(tok, [response], "Aland and Cland")
    # Assert
    assert unnamed is None
    assert named == Derivation("sum_across_places")


def test_many_named_places_are_summed_only_all_together() -> None:
    # Arrange: ten named places (more than MAX_NAMED) and one unnamed in the middle: a subset of the named is
    # not tried, all ten together are.
    places = [f"P{i}land" for i in range(10)]
    values = [1, 1000, 3, 1000, 5, 1000, 7, 1000, 9, 1000]
    response = _table([*places[:5], "Xland", *places[5:]], [*values[:5], 50000, *values[5:]])
    named = " ".join(places)
    counter = SumCounter()
    # Act
    subset = find_derivation(tokens("25")[0], [response], named, counter)
    whole = find_derivation(tokens("5025")[0], [response], named)
    # Assert
    assert len(places) > MAX_NAMED
    assert subset is None
    assert whole == Derivation("sum_across_places")
    assert counter.tried == 1 + 55 + 1  # the whole group, every run of rows, all named places together


def test_sum_counter_counts_allowed_searches_only() -> None:
    # Arrange: a year-to-date column (forbidden across weeks) and nothing allowed to try.
    response = "location,year,week,ytd_cases\nToyland,2024,1,10\nToyland,2024,2,25\n"
    counter = SumCounter()
    # Act
    got = find_derivation(tokens("35")[0], [response], "", counter)
    # Assert
    assert got == Derivation("running_total_summed_across_weeks")
    assert counter.tried == 0


def test_total_row_added_needs_the_total_row_in_the_sum() -> None:
    # Arrange: 30 + 40 = 70 uses no total row; 70 + 100 = 170 does.
    response = _table(["Aland", "Bland", "Cland", "TOTAL"], [30, 500, 40, 100])
    # Act
    without_total = find_derivation(tokens("70")[0], [response])
    with_total = find_derivation(tokens("170")[0], [response])
    # Assert
    assert without_total is None
    assert with_total == Derivation("total_row_added")


def test_dates_read_written_dates_with_their_year_as_iso() -> None:
    # Act
    got = dates("Week ending November 21, 2026 and 28 Nov 2026; Sept 5th, 2025; May 3 cases; Nov 32, 2026")
    # Assert
    assert got == [
        ("November 21, 2026", "2026-11-21"),
        ("28 Nov 2026", "2026-11-28"),
        ("Sept 5th, 2025", "2025-09-05"),
    ]
