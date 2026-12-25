# SPDX-License-Identifier: Apache-2.0
"""Fuzz the weekly_table_rows staging step: publisher column names and rows of arbitrary text.

The first lines of the input are one dataset's column names; the last line is one of its rows. The row is written as
the load writes it (adapters.socrata.table_pages): a publisher's JSON object, as JSON text. Property: the step makes
exactly the rows it says it should, or none (no readable column group: the core then refuses the load on that count),
or refuses the column list (DuckDB's error()). Any other exception, such as a
statement the step's own text breaks, is a finding. Time and memory are bounded by the libFuzzer options in fuzz/fuzz_weekly_table_rows.options.
"""

from __future__ import annotations

import json
import sys

import atheris

with atheris.instrument_imports():
    import duckdb

    from health_data_registry.adapters.extensions import weekly_table_rows

# The arguments of catalog/cdc_nndss_weekly_2014_2021.yaml, copied here so the harness needs no catalog files at run
# time; keep the two in step.
ARGS = weekly_table_rows.Args.model_validate(
    {
        "current": {"into": "current_week", "pattern": r"Current\s+week"},
        "measures": [
            {"into": "previous_52_week_median", "pattern": r"(?:Previous\s+)?52\s+weeks?\s+Med"},
            {"into": "previous_52_week_max", "pattern": r"(?:Previous\s+)?52\s+weeks?(?:\s+Max)?"},
        ],
        "optional": ["previous_52_week_median"],
        "cumulative": {"into": "cumulative_ytd", "pattern": r"Cum\s+([0-9]{4})"},
        "keys": {"reporting_area": ["reporting_area"]},
        "ignore_fields": "geocod.*",
        "flag_suffix": "flag",
        "status_suffixes": ["Confirmed", "Probable", "Total"],
        "footnote_marks": "§¶†‡*^#¹²³⁴⁵⁶⁷⁸⁹⁰",
    }
)


class Finding(AssertionError):
    """The step returned something outside its contract."""


def _row(text: str) -> str:
    """The publisher_row the load would hold for a row the publisher sent as ``text``."""
    try:
        sent = json.loads(text)
    except (ValueError, RecursionError):
        sent = None
    cells = sent if isinstance(sent, dict) else {"reporting_area": text}
    return json.dumps(cells, ensure_ascii=False).encode("utf-8", "replace").decode("utf-8")


def TestOneInput(data: bytes) -> None:
    *names, row = data.decode("utf-8", errors="replace").split("\n")
    records = [("column", "t", f"f{i}", name, str(i), "number", None, None) for i, name in enumerate(names)]
    records.append(("row", "t", None, None, None, None, _row(row), "h"))
    with duckdb.connect() as con:
        con.execute(f"CREATE TABLE raw ({', '.join(f'{f} VARCHAR' for f in weekly_table_rows.INPUTS)})")
        con.executemany("INSERT INTO raw VALUES (?, ?, ?, ?, ?, ?, ?, ?)", records)
        step = weekly_table_rows.staging(ARGS, "raw", weekly_table_rows.INPUTS)
        try:
            made = con.execute(f"FROM {step.sql}").fetchall()
            expected = con.execute(str(step.expected_rows)).fetchone()
        except duckdb.InvalidInputException:
            return
        if expected is None or (made and len(made) != expected[0]):
            raise Finding(f"made {len(made)} rows, expected {expected}")


def main() -> None:
    atheris.Setup(sys.argv, TestOneInput)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
