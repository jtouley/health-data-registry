"""field_parts (hook staging): one published field's parts, each as printed, the same in the lake, the live read and
the generated dbt staging model. Synthetic values only."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import duckdb
import pytest
from pydantic import ValidationError

from health_data_registry.adapters.extensions import ExtensionLayoutRefused
from health_data_registry.adapters.extensions import field_parts as fp
from health_data_registry.live import load_live
from health_data_registry.registry import Dataset, load_registry
from health_data_registry.store import build_snapshot, write_ndjson
from tests.adapters.staging_extensions_helpers import dbt_staging_rows
from tests.conftest import CATALOG, CONTRACT, raw_fetch, write_registry

pytestmark = pytest.mark.usefixtures("no_sockets")

BOUND = r"(-?[0-9]+), (-?[0-9]+)"
ARGS = {"field": "ci", "pattern": BOUND, "into": ["ci_low", "ci_high"]}
EXTENDED = CATALOG.replace(
    "  portal: socrata\n",
    "  portal: socrata\n  extensions:\n"
    f"    - {{name: field_parts, hook: staging, args: {{field: ci, pattern: '{BOUND}', into: [ci_low, ci_high]}}}}\n",
)
COLUMN = """\
      - name: {name}
        physicalType: {physical}
        logicalType: {logical}
        description: {name} as published (toy).
        customProperties: [{{property: role, value: attribute}}, {{property: missingCodes, value: ["n/a"]}}]
"""
WITH_PARTS = CONTRACT + "".join(
    COLUMN.format(name=name, physical=physical, logical=logical)
    for name, physical, logical in (
        ("ci", "VARCHAR", "string"),
        ("ci_low", "BIGINT", "integer"),
        ("ci_high", "BIGINT", "integer"),
    )
)
PRINTED = {
    "Ohio": ("22, 49", 22, 49),
    "Iowa": ("-3, 20", -3, 20),
    "Utah": ("n/a", None, None),
    "Maine": ("22 to 49", None, None),
    "Texas": ("22, 49, 60", None, None),
    "Idaho": ("", None, None),
}
RECORDS = [
    {"states": area, "year": "2024", "label": "Legionellosis", "m1": "1", "m2": "1.0", "ci": printed}
    for area, (printed, _low, _high) in PRINTED.items()
]
SELECT = "SELECT reporting_area, ci, ci_low, ci_high FROM {} ORDER BY reporting_area"


@pytest.fixture
def parted(tmp_path: Path) -> Dataset:
    root = write_registry(tmp_path / "parts", catalog=EXTENDED, contract=WITH_PARTS)
    return load_registry(root).get("toy_cases")


def test_lake_live_and_dbt_split_alike_and_keep_every_row(parted: Dataset, tmp_path: Path) -> None:
    lake = tmp_path / "lake"
    lake.mkdir()
    nd = tmp_path / "p.ndjson"
    write_ndjson(nd, RECORDS)
    build_snapshot(lake, parted, [raw_fetch("https://data.cdc.gov/resource/toy0-toy0.csv", RECORDS)], [nd])
    con = duckdb.connect(str(next(lake.rglob("data.duckdb"))), read_only=True)
    lake_rows = con.execute(SELECT.format("toy_cases")).fetchall()
    con.close()
    mem = duckdb.connect()
    load_live(mem, parted, [dict(r) for r in RECORDS])
    # "n/a" is the ci column's declared missing code, so it reads as empty there; "" is kept as sent.
    want = sorted((area, None if p == "n/a" else p, low, high) for area, (p, low, high) in PRINTED.items())
    assert lake_rows == want
    assert mem.execute(SELECT.format("toy_cases")).fetchall() == want
    assert dbt_staging_rows(parted, RECORDS, SELECT) == want


def test_parts_are_as_printed_and_a_group_that_matched_nothing_is_empty() -> None:
    args = fp.Args.model_validate(
        {"field": "v", "pattern": r"\s*([0-9.]+)( \*)?\s*", "into": ["num", "mark"]}
    )
    step = fp.staging(args, "(VALUES (' 08.50 '), ('7 *'), (NULL)) t(v)", ["v"])
    got = duckdb.connect().execute(f"SELECT * FROM {step.sql}").fetchall()
    assert got == [(" 08.50 ", "08.50", None), ("7 *", "7", " *"), (None, None, None)]
    assert step.fields == ("v", "num", "mark") and step.rows_per_row == 1


@pytest.mark.parametrize(
    ("fields", "match"),
    [(["other"], "no longer has the column ci"), (["ci", "CI_Low"], "already has a field named ci_low")],
)
def test_a_file_the_step_would_misread_is_refused(fields: list[str], match: str) -> None:
    with pytest.raises(ExtensionLayoutRefused, match=match):
        fp.staging(fp.Args.model_validate(ARGS), "raw", fields)


@pytest.mark.parametrize(
    ("change", "match"),
    [
        ({"into": ["ci_low"]}, "exactly 1 group"),
        ({"into": ["ci_low", "ci_low"]}, "names each field once"),
        ({"into": ["ci_low", "High"]}, "lower case"),
        ({"into": ["ci", "ci_high"]}, "names new fields"),
        ({"pattern": r"(a){{(b)"}, "control character"),
        ({"pattern": r"(a)\1(b)"}, "linear time"),
    ],
)
def test_bad_arguments_are_refused_at_load(change: dict[str, Any], match: str) -> None:
    with pytest.raises(ValidationError, match=match):
        fp.Args.model_validate({**ARGS, **change})
