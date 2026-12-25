"""Staging of a date the publisher writes in its own layout (customProperties dateFormat; CMS writes 12/31/2025).

Synthetic values only (hard rule 5). The raw layer keeps the publisher's text (hard rule 15); staging reads it as a
date with the declared strptime format, so a year bound on the period finds it (query.py compares DATE columns as
dates). A value that doesn't fit the layout stops the load instead of becoming a different date.
"""

from __future__ import annotations

import datetime
from typing import Any

import duckdb
import pytest

from health_data_registry.registry import RegistryError, parse_contract
from health_data_registry.staging import stage


def _contract(ptype: str = "DATE", fmt: Any = "%m/%d/%Y") -> Any:
    logical = {"DATE": "date", "TIMESTAMP": "timestamp", "VARCHAR": "string"}[ptype]
    custom = [{"property": "role", "value": "dimension"}, {"property": "sourceField", "value": "End Date"}]
    if fmt is not None:
        custom.append({"property": "dateFormat", "value": fmt})
    doc = {
        "apiVersion": "v3.2.0",
        "kind": "DataContract",
        "id": "toy",
        "version": "0.1.0",
        "schema": [{"name": "toy", "customProperties": [{"property": "totalRows", "value": "none"}],
                    "properties": [{"name": "end_date", "physicalType": ptype, "logicalType": logical,
                                    "description": "Last day of the period.", "customProperties": custom}]}],
        "customProperties": [{"property": "unreliableRule", "value": {"kind": "none", "description": "None."}}],
    }  # fmt: skip
    return parse_contract(doc, expected_id="toy")


def _stage(contract: Any, values: list[str | None]) -> list[Any]:
    con = duckdb.connect()
    con.execute('CREATE TABLE src ("End Date" VARCHAR)')
    con.executemany("INSERT INTO src VALUES (?)", [[v] for v in values])
    stage(con, contract, "src", table="t")
    return [r[0] for r in con.execute("SELECT end_date FROM t").fetchall()]


def test_the_publishers_layout_reads_as_a_date_and_empty_stays_empty() -> None:
    assert _stage(_contract(), ["12/31/2025", " 06/30/2024 ", "", None]) == [
        datetime.date(2025, 12, 31),
        datetime.date(2024, 6, 30),
        None,
        None,
    ]


def test_a_date_in_another_layout_is_left_empty() -> None:
    assert _stage(_contract(), ["2025-12-31"]) == [None]


def test_without_a_format_iso_dates_still_read() -> None:
    assert _stage(_contract(fmt=None), ["2025-12-31"]) == [datetime.date(2025, 12, 31)]


def test_an_english_month_abbreviation_reads_as_a_date_in_any_letter_case() -> None:
    assert _stage(_contract(fmt="%d%b%Y"), ["10JUL2010", "01dec2019", " 29Feb2020 ", "", None]) == [
        datetime.date(2010, 7, 10),
        datetime.date(2019, 12, 1),
        datetime.date(2020, 2, 29),
        None,
        None,
    ]


@pytest.mark.parametrize("value", ["10JULY2010", "10XXX2010", "31FEB2010", "10072010", "2010-07-10"])
def test_text_that_is_not_that_layout_is_left_empty(value: str) -> None:
    assert _stage(_contract(fmt="%d%b%Y"), [value]) == [None]


@pytest.mark.parametrize(
    "fmt,value",
    [("%Y%m%d", "20100710"), ("%d.%m.%Y", "10.07.2010"), ("%Y-%m-%dT%H:%M:%S", "2010-07-10T00:00:00")],
)
def test_the_numeric_layouts_read_as_before(fmt: str, value: str) -> None:
    assert _stage(_contract(fmt=fmt), [value]) == [datetime.date(2010, 7, 10)]


@pytest.mark.parametrize(
    "ptype,fmt",
    [
        ("VARCHAR", "%m/%d/%Y"),
        ("DATE", "%m/%d"),
        ("DATE", "%Y%j"),
        ("DATE", "%Y'; DROP"),
        ("DATE", 2025),
        ("DATE", "%d%B%Y"),
        ("DATE", "%d%b%y"),
        ("DATE", "%a %d%b%Y"),
        ("DATE", "%d%b"),
    ],
)
def test_a_date_format_is_a_plain_layout_on_a_date_column(ptype: str, fmt: Any) -> None:
    with pytest.raises(RegistryError, match="dateFormat"):
        _contract(ptype, fmt)
