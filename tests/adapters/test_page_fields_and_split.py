"""html_table's page_fields and wide_to_long's value_names and split (#549), on synthetic pages and rows only."""

from __future__ import annotations

from typing import Any

import duckdb
import pytest
from pydantic import ValidationError

from health_data_registry.adapters import LayoutError, method_digest, pages, publisher_fields
from health_data_registry.adapters.extensions import wide_to_long as wtl
from health_data_registry.adapters.html_table import read_table
from health_data_registry.source_config import HtmlTableConfig
from tests.adapters.helpers import Site, config_of, entry, published

URL = "https://data.example.gov/toy/data"
HEADED = (
    b"<html><body><h2>Number of Cases <br> by Sex<br> Wayne County, Michigan Residents, 2001-2024</h2>"
    b'<table id="TC"><thead><tr><th>Gender</th><th>2023</th></tr></thead>'
    b"<tbody><tr><td>Total</td><td>4</td></tr></tbody></table></body></html>"
)
FIELDS: dict[str, Any] = {
    "area_heading": {"selector": "h2"},
    "area_name": {"selector": "h2", "pattern": ".* by Sex (.+) Residents, \\d{4}-\\d{4}"},
}


def block(**over: Any) -> dict[str, Any]:
    return {"shape": "table", "table_selector": "#TC", "page_fields": FIELDS, **over}


def test_page_fields_keep_the_headings_text_and_the_part_its_pattern_names() -> None:
    got = published(list(pages(entry("html_table", block()), Site({URL: HEADED})))[0])
    assert got == [
        {
            "Gender": "Total",
            "2023": "4",
            "area_heading": "Number of Cases by Sex Wayne County, Michigan Residents, 2001-2024",
            "area_name": "Wayne County, Michigan",
        }
    ]
    assert {"area_heading", "area_name"} <= publisher_fields(
        entry("html_table", block()), Site({URL: HEADED})
    )


@pytest.mark.parametrize(
    ("content", "match"),
    [
        (HEADED.replace(b"<h2>", b"<h3>").replace(b"</h2>", b"</h3>"), "0 elements for area_heading"),
        (HEADED.replace(b"<body>", b"<body><h2>Another</h2>"), "2 elements for area_heading"),
        (HEADED.replace(b"Residents", b"Visitors"), "area_name reads"),
    ],
)
def test_a_page_field_missing_twice_or_off_its_pattern_is_refused(content: bytes, match: str) -> None:
    e = entry("html_table", block())
    with pytest.raises(LayoutError, match=match):
        read_table(e, config_of(e, HtmlTableConfig), content)


@pytest.mark.parametrize(
    ("over", "match"),
    [
        ({"page_fields": {"Area": {"selector": "h2"}}}, "lower case"),
        ({"page_fields": {"a1": {"selector": "h2:first-child"}}}, "supported selector"),
        ({"page_fields": {"a1": {"selector": "h2", "pattern": "no group"}}}, "exactly 1 group"),
        ({"page_fields": {"a1": {"selector": "h2", "pattern": "(a)\\1"}}}, "linear time"),
        ({"page_fields": {"document_url": {"selector": "h2"}}}, "adapter itself adds"),
        ({"page_fields": {"table_row": {"selector": "h2"}}, "row_field": "table_row"}, "own name"),
        ({"page_fields": {}}, "at least 1"),
    ],
)
def test_page_field_refusals_at_catalog_load(over: dict[str, Any], match: str) -> None:
    with pytest.raises(ValidationError, match=match):
        entry("html_table", block(**over))


@pytest.mark.parametrize(
    ("pattern", "content"),
    [
        # An optional group the page leaves out: the group is None.
        (".* by Sex(.+)? Residents, \\d{4}-\\d{4}", HEADED.replace(b" Wayne County, Michigan", b"")),
        # A group that keeps only a space.
        (".* by Sex(.*)Wayne County, Michigan Residents, \\d{4}-\\d{4}", HEADED),
    ],
)
def test_a_page_field_whose_group_keeps_nothing_is_refused(pattern: str, content: bytes) -> None:
    # Both patterns pass the catalog's one-group check; a page where the group keeps nothing would put no place on
    # every row, so the read is refused instead.
    e = entry("html_table", block(page_fields={"area_name": {"selector": "h2", "pattern": pattern}}))
    with pytest.raises(LayoutError, match="the part the catalog keeps is empty"):
        read_table(e, config_of(e, HtmlTableConfig), content)


def test_a_table_column_named_like_a_page_field_is_refused() -> None:
    e = entry("html_table", block())
    clash = HEADED.replace(b"<th>2023</th>", b"<th>Area_Name</th>")
    with pytest.raises(LayoutError, match="named area_name"):
        read_table(e, config_of(e, HtmlTableConfig), clash)


def test_page_fields_change_the_method_digest_only_when_set() -> None:
    plain = entry("html_table", {"shape": "table", "table_selector": "#TC"})
    assert "page_fields" not in plain.source.config().model_dump(mode="json")
    assert method_digest(plain) != method_digest(entry("html_table", block()))


# ------------------------------------------------------------------------------- wide_to_long's options

BARE = {
    "keep": ["Gender"],
    "stubs": [""],
    "value_names": ["cell"],
    "key_field": "Year",
    "expected_keys": ["2023", "2024"],
}
SPLIT = {**BARE, "split": {"value": "cell", "separator": "�", "into": ["cell", "cell_margin"]}}


def _run(sql: str, rows: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
    con = duckdb.connect()
    cols = list(rows[0])
    con.execute("CREATE TABLE raw (" + ", ".join(f'"{c}" VARCHAR' for c in cols) + ")")
    con.executemany(
        f"INSERT INTO raw VALUES ({', '.join('?' for _ in cols)})", [[r[c] for c in cols] for r in rows]
    )
    return sorted(con.execute(f"SELECT * FROM {sql}").fetchall(), key=str)


def test_a_bare_year_header_lands_in_its_named_column() -> None:
    step = wtl.staging(wtl.Args.model_validate(BARE), "raw", ["Gender", "2023", "2024"])
    assert step.fields == ("Gender", "Year", "cell") and step.rows_per_row == 2
    assert _run(step.sql, [{"Gender": "Total", "2023": "12,631", "2024": "*"}]) == [
        ("Total", "2023", "12,631"),
        ("Total", "2024", "*"),
    ]


def test_split_cuts_at_the_separator_and_keeps_both_parts_as_printed() -> None:
    step = wtl.staging(wtl.Args.model_validate(SPLIT), "raw", ["Gender", "2023", "2024"])
    assert step.fields == ("Gender", "Year", "cell", "cell_margin")
    rows = [
        {"Gender": "Total", "2023": "618.2�10.7", "2024": "-"},
        {"Gender": "Male", "2023": None, "2024": " 3 "},
    ]
    assert _run(step.sql, rows) == sorted(
        [
            ("Total", "2023", "618.2", "10.7"),
            ("Total", "2024", "-", None),
            ("Male", "2023", None, None),
            ("Male", "2024", " 3 ", None),
        ],
        key=str,
    )


def test_a_value_with_the_separator_twice_stops_the_load() -> None:
    step = wtl.staging(wtl.Args.model_validate(SPLIT), "raw", ["Gender", "2023", "2024"])
    with pytest.raises(duckdb.Error, match="more than once"):
        _run(step.sql, [{"Gender": "Total", "2023": "1�2�3", "2024": "1"}])


def test_a_source_without_the_options_stages_as_before() -> None:
    args = {"keep": ["STATE"], "stubs": ["POP"], "key_field": "YEAR", "expected_keys": ["2023", "2024"]}
    parsed = wtl.Args.model_validate(args)
    assert parsed.names() == ["POP"] and parsed.out_values() == ["POP"]
    assert "value_names" not in args and parsed.split is None


@pytest.mark.parametrize(
    ("args", "match"),
    [
        ({**BARE, "value_names": None}, "needs a column name"),
        ({**BARE, "value_names": ["a", "b"]}, "one distinct name per stub"),
        ({**BARE, "value_names": [""]}, "non-empty"),
        ({**BARE, "stubs": ["", ""], "value_names": ["a", "b"]}, "each stub once"),
        ({**BARE, "value_names": ["Gender"]}, "their own name"),
        ({**SPLIT, "split": {"value": "nope", "separator": "x", "into": ["a", "b"]}}, "not a value column"),
        ({**SPLIT, "split": {"value": "cell", "separator": "", "into": ["a", "b"]}}, "at least 1 character"),
        (
            {**SPLIT, "split": {"value": "cell", "separator": "x", "into": ["a", "a"]}},
            "their own non-empty names",
        ),
        ({**SPLIT, "split": {"value": "cell", "separator": "x", "into": ["Gender", "b"]}}, "their own name"),
        ({**SPLIT, "split": {"value": "cell", "separator": "x", "into": ["a"]}}, "at least 2 items"),
        # '---' holds '--' once or twice depending on where the count starts: refused at load.
        ({**SPLIT, "split": {"value": "cell", "separator": "--", "into": ["a", "b"]}}, "overlap itself"),
        ({**SPLIT, "split": {"value": "cell", "separator": "aba", "into": ["a", "b"]}}, "overlap itself"),
    ],
)
def test_option_refusals(args: dict[str, Any], match: str) -> None:
    with pytest.raises(ValidationError, match=match):
        wtl.Args.model_validate(args)


def _templated(**params: Any) -> dict[str, Any]:
    pset = {"fields": ["area"], "values": [["82"]], **params}
    return block(pages={"url_template": "https://{host}/t?a={area}", "parameters": [pset]})


@pytest.mark.parametrize(
    ("params", "match"),
    [
        ({"place_field": "area_name"}, "declares places too"),
        ({"place_field": "title", "places": ["Wayne"], "always": ["Wayne"]}, "not one of the page_fields"),
    ],
)
def test_place_field_refusals_at_catalog_load(params: dict[str, Any], match: str) -> None:
    with pytest.raises(ValidationError, match=match):
        entry("html_table", _templated(**params))


def test_place_field_changes_the_method_digest_only_when_set() -> None:
    plain = entry("html_table", _templated(places=["Wayne"], always=["Wayne"]))
    assert "place_field" not in plain.source.config().model_dump(mode="json")["pages"]["parameters"][0]
    set_ = entry("html_table", _templated(places=["Wayne"], always=["Wayne"], place_field="area_name"))
    assert method_digest(plain) != method_digest(set_)
