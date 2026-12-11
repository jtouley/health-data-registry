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


def test_a_date_in_another_layout_stops_the_load() -> None:
    with pytest.raises(Exception, match="(?i)strptime|could not parse|format"):
        _stage(_contract(), ["2025-12-31"])


def test_without_a_format_iso_dates_still_read() -> None:
    assert _stage(_contract(fmt=None), ["2025-12-31"]) == [datetime.date(2025, 12, 31)]


@pytest.mark.parametrize(
    "ptype,fmt",
    [("VARCHAR", "%m/%d/%Y"), ("DATE", "%m/%d"), ("DATE", "%Y%j"), ("DATE", "%Y'; DROP"), ("DATE", 2025)],
)
def test_a_date_format_is_a_plain_layout_on_a_date_column(ptype: str, fmt: Any) -> None:
    with pytest.raises(RegistryError, match="dateFormat"):
        _contract(ptype, fmt)
