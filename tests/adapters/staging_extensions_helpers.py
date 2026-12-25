"""Shared by tests/adapters/test_staging_extensions.py and the tests that import from it (moved out of that test module as-is)."""

from __future__ import annotations

from typing import cast

import duckdb
import pytest

from health_data_registry.adapters.extensions.pubmed_record import INPUTS as PUBMED_INPUTS
from health_data_registry.adapters.extensions.weekly_table_rows import INPUTS as WEEKLY_INPUTS
from health_data_registry.adapters.row_guard import RowLevelRefused
from health_data_registry.registry import Contract
from health_data_registry.staging import stage_entry


def row_level_staging_is_refused(name: str) -> None:
    """A staging extension whose output fields are one row per person is refused by the core's guard."""
    from tests.adapters.helpers import entry

    args, present = {
        "wide_to_long": ({"keep": ["Age", "Sex"], "stubs": ["Onset "], "key_field": "Year",
                          "expected_keys": ["2024"]}, {"Age", "Sex", "Onset 2024"}),
        "mmwr_week_ending": ({"year_field": "Year", "week_field": "Week", "into": "Onset date"},
                             {"Age", "Sex", "Year", "Week"}),
        "column_groups": ({"keep": ["Age", "Sex"], "key_field": "Year", "value_names": ["Onset "],
                           "groups": {"2024": ["Onset 2024"]}, "covers": "Onset .*"}, {"Age", "Sex", "Onset 2024"}),
        "codebook_decode": ({"kind_field": "kind", "data_kind": "data", "codebook_kind": "book", "code_field": "id",
                             "type_field": "vtid", "label_field": "name", "as_of_field": "at", "publisher": "CDC",
                             "decode": [{"field": "p0", "type": "6", "into": "Sex"},
                                        {"field": "p1", "type": "7", "into": "Age"}], "names": {}},
                            {"kind", "p0", "p1", "id", "vtid", "name", "at"}),
        "label_columns": ({"columns": {"Onset date": [{"when": {"Age": "([0-9]+)"}, "from": "Age", "then": r"\1"}]}},
                          {"Age", "Sex"}),
        "inline_markup": ({"columns": ["Sex"]}, {"Patient Name", "Age", "Sex"}),
        # Every raw column is handed on, so a load holding person-level columns beside PubMed's is caught.
        "pubmed_record": ({}, {*PUBMED_INPUTS, "Patient Name", "Age", "Sex"}),
        # A dataset's column names are inside its records: the step's own output fields are what this guard reads
        # (each row's table goes to the page guard, adapters.socrata.table_pages).
        "weekly_table_rows": (
            {
                "current": {"into": "onset_date", "pattern": "Onset"},
                "measures": [{"into": "age", "pattern": "Age"}],
                "cumulative": {"into": "sex", "pattern": "Sex ([0-9]{4})"},
                "keys": {"patient_name": ["patient"]},
                "ignore_fields": "x",
                "flag_suffix": "flag",
                "footnote_marks": "*",
            },
            set(WEEKLY_INPUTS),
        ),
    }[name]  # fmt: skip
    e = entry("https_file", {"format": "csv"}, extensions=[{"name": name, "hook": "staging", "args": args}])
    with pytest.raises(RowLevelRefused):
        stage_entry(duckdb.connect(), e, cast(Contract, None), "raw", table="t", present=present)
