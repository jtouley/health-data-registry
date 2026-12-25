"""Read a tool's CSV answer back as rows keyed by field name (the CSV prints plain headings, #951)."""

from __future__ import annotations

from typing import Any

from health_data_registry.tools import csv_records


def rows_of(out: Any) -> list[dict[str, str]]:
    return csv_records(out if isinstance(out, str) else out.render("csv"))
