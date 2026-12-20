"""Every tool's CSV prints plain headers for clinicians; fmt="json" keeps the field names (#951)."""

from __future__ import annotations

from health_data_registry import tools
from health_data_registry.tools import CSV_HEADERS, RAW_HEADERS, Result, csv_header, csv_records, json_name


def test_each_header_reads_back_to_one_field_name() -> None:
    assert len({h.casefold() for h in CSV_HEADERS.values()}) == len(CSV_HEADERS)
    for name, header in CSV_HEADERS.items():
        assert json_name(header) == name
    # A column not listed is printed in words, and read back the same.
    assert (
        csv_header("points_used_here") == "Points used here"
        and json_name("Points used here") == "points_used_here"
    )


def test_csv_prints_plain_headers_and_json_keeps_names() -> None:
    res = Result(
        ["location", "year", "rate_per_100k", "lower_95", "source_id"], [["Michigan", 2024, 1.5, 1.1, "x"]]
    )
    text = res.render("csv")
    assert isinstance(text, str)
    assert text.splitlines()[0] == 'Place,Year,"Rate per 100,000","95% interval, lower",Source'
    assert "_" not in text.splitlines()[0]
    assert csv_records(text) == [
        {"location": "Michigan", "year": "2024", "rate_per_100k": "1.5", "lower_95": "1.1", "source_id": "x"}
    ]
    out = Result(["location", "rate_per_100k"], [["Michigan", 1.5]]).render("json")
    assert isinstance(out, dict) and out["columns"] == ["location", "rate_per_100k"]


def test_query_sql_keeps_the_names_its_select_gives() -> None:
    token = RAW_HEADERS.set(True)
    try:
        text = Result(["year", "rate_per_100k"], [[2024, 1.5]]).render("csv")
    finally:
        RAW_HEADERS.reset(token)
    assert isinstance(text, str) and text.splitlines()[0] == "year,rate_per_100k"
    assert tools.csv_header("year") == "Year"
