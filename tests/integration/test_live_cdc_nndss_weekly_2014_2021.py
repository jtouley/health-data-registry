"""Live contract test for cdc_nndss_weekly_2014_2021: each listed data.cdc.gov dataset's column names still read
as whole groups of figures and flags. It reads column lists only (no rows), through the staging step itself."""

from __future__ import annotations

from pathlib import Path

import duckdb
import pytest

from health_data_registry.adapters.extensions import resolved, weekly_table_rows
from health_data_registry.registry import load_registry
from health_data_registry.store import write_ndjson
from tests.integration import _live

DS = "cdc_nndss_weekly_2014_2021"
pytestmark = pytest.mark.network


def test_every_listed_dataset_s_columns_still_read(tmp_path: Path) -> None:
    cat = _live.load(DS)[0]
    entry = load_registry(_live.ROOT).get(DS).entry
    [(_ext, args)] = resolved(entry.source.extensions, "staging")
    records = []
    for table in cat["source"]["socrata"]["tables"]:
        meta = _live.get_json(cat, f"https://{cat['source']['host']}/api/views/{table['id']}.json")
        records += [
            {
                "record_kind": "column",
                "nndss_table": table["id"],
                "field": column["fieldName"],
                "column_name": column["name"],
                "position": str(i),
                "data_type": column["dataTypeName"],
                "publisher_row": None,
            }
            for i, column in enumerate(meta["columns"])
            if not column["fieldName"].startswith(":")
        ]
        # One made-up empty row per dataset, so the step makes one row per condition it reads in that dataset.
        records.append(
            {"record_kind": "row", "nndss_table": table["id"], "publisher_row": "{}", "row_sha256": ""}
        )
    path = tmp_path / "columns.ndjson"
    write_ndjson(path, records)
    with duckdb.connect() as con:
        con.read_json(str(path), format="newline_delimited").create_view("raw")
        step = weekly_table_rows.staging(args, "raw", weekly_table_rows.INPUTS)
        found = con.execute(f"SELECT nndss_table FROM {step.sql}").fetchall()  # noqa: S608 - the step's SQL
    assert {t for (t,) in found} == {t["id"] for t in cat["source"]["socrata"]["tables"]}
