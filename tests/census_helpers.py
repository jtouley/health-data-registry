"""Synthetic Census county rows for tests, in the publisher's wide layout (one POPESTIMATE<year> column a year)."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

import duckdb

from health_data_registry.adapters import https_csv
from health_data_registry.registry import CatalogEntry
from health_data_registry.staging import staged_source

YEARS = tuple(str(y) for y in range(2020, 2026))


def wide(rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """One row a place and year (YEAR, POPESTIMATE) as the file lays it out; a year not given is left blank."""
    places: dict[tuple[Any, ...], dict[str, Any]] = {}
    for row in rows:
        place = {k: v for k, v in row.items() if k not in ("YEAR", "POPESTIMATE")}
        out = places.setdefault(tuple(place.items()), place | {f"POPESTIMATE{y}": "" for y in YEARS})
        out[f"POPESTIMATE{row['YEAR']}"] = row["POPESTIMATE"]
    return list(places.values())


def pivoted(entry: CatalogEntry, records: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """A file's records as the source's staging step pivots them, in memory (live checks write nothing)."""
    fields = list(records[0])
    sql, _fields, _rows = staged_source(entry, "raw", set(fields))
    shape = json.dumps([dict.fromkeys(fields, "VARCHAR")])
    con = duckdb.connect()
    con.execute(
        f"CREATE TABLE raw AS SELECT unnest(from_json(?, '{shape}'), recursive := true)",  # noqa: S608
        [json.dumps(list(records))],
    )
    cursor = con.execute(f"SELECT * FROM {sql}")  # noqa: S608 - the generated pivot over that table
    names = [d[0] for d in cursor.description or []]
    return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]


def check_pivot_keeps_every_value(entry: CatalogEntry, content: bytes) -> None:
    """Live: the file has one column per year of 2020-2025, and staging's pivot keeps every value of each."""
    header, rows = https_csv.read_rows(entry, content)
    years = [c[len("POPESTIMATE") :] for c in header if c.startswith("POPESTIMATE")]
    assert years == list(YEARS)
    records = pivoted(entry, https_csv.records(entry, content))
    assert len(records) == len(rows) * len(years)
    kept = entry.source.extensions[0].args["keep"]
    sent = {(*(r[c] for c in kept), y): r[f"POPESTIMATE{y}"] for r in rows for y in years}
    assert {(*(r[c] for c in kept), r["YEAR"]): r["POPESTIMATE count"] for r in records} == sent
