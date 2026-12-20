"""Staging of a publisher field that packs several values into one text (customProperties textPart, #172).

Synthetic values only (hard rule 5). The raw field stays as sent; each part column reads its part and is typed as
usual, empty stays empty, and a value that isn't exactly the declared parts stops the load (hard rules 1 and 15).
"""

from __future__ import annotations

from typing import Any

import duckdb
import pytest

from health_data_registry.registry import RegistryError, parse_contract
from health_data_registry.staging import PublisherDataRefused, stage


def _part(name: str, part: Any, *, parts: Any = 2, sep: Any = " to ") -> dict[str, Any]:
    return {"name": name, "physicalType": "DOUBLE", "logicalType": "number", "description": "One end.",
            "customProperties": [{"property": "role", "value": "measure"},
                                 {"property": "sourceField", "value": "ci"},
                                 {"property": "textPart", "value": {"separator": sep, "part": part, "parts": parts}}]}  # fmt: skip


def _contract(*parts: dict[str, Any]) -> Any:
    props: list[dict[str, Any]] = [
        {"name": "place", "physicalType": "VARCHAR", "logicalType": "string", "required": True,
         "description": "Place.", "customProperties": [{"property": "role", "value": "dimension"}]},
        {"name": "ci", "physicalType": "VARCHAR", "logicalType": "string", "description": "As sent.",
         "customProperties": [{"property": "role", "value": "attribute"}]},
        *(parts or (_part("lower", 1), _part("upper", 2))),
    ]  # fmt: skip
    doc = {
        "apiVersion": "v3.2.0", "kind": "DataContract", "id": "toy", "version": "0.1.0",
        "schema": [{"name": "toy", "customProperties": [{"property": "totalRows", "value": "none"}],
                    "properties": props}],
        "customProperties": [{"property": "unreliableRule", "value": {"kind": "none", "description": "None."}}],
    }  # fmt: skip
    return parse_contract(doc, expected_id="toy")


def _stage(values: list[str | None]) -> list[tuple[Any, ...]]:
    con = duckdb.connect()
    con.execute("CREATE TABLE src (place VARCHAR, ci VARCHAR)")
    con.executemany("INSERT INTO src VALUES (?, ?)", [[f"p{i}", v] for i, v in enumerate(values)])
    stage(con, _contract(), "src", table="t")
    return con.execute("SELECT * FROM t ORDER BY place").fetchall()


def test_each_part_is_read_and_typed_and_the_text_stays_as_sent() -> None:
    assert _stage(["60.3 to 68.3", " 1 to 2 ", None, ""]) == [
        ("p0", "60.3 to 68.3", 60.3, 68.3),
        ("p1", " 1 to 2 ", 1.0, 2.0),
        ("p2", None, None, None),
        ("p3", "", None, None),
    ]


@pytest.mark.parametrize("bad", ["60.3-68.3", "1 to 2 to 3"])
def test_a_value_that_is_not_the_declared_parts_stops_the_load(bad: str) -> None:
    with pytest.raises(PublisherDataRefused, match="isn't written as the parts the contract declares"):
        _stage(["60.3 to 68.3", bad])


@pytest.mark.parametrize(
    "column",
    [
        _part("lower", 0),
        _part("lower", 3),
        _part("lower", 1, parts=1),
        _part("lower", True),
        _part("lower", 1, sep=" "),
        _part("lower", 1, sep="'"),
    ],
)
def test_a_text_part_that_does_not_name_one_part_of_several_is_refused(column: dict[str, Any]) -> None:
    with pytest.raises(RegistryError, match="textPart"):
        _contract(column)
