"""What the tests of live-only sources check the same way."""

from __future__ import annotations

from typing import Any

from health_data_registry.tools import csv_records


def csv_rows(out: Any) -> list[dict[str, str]]:
    """A tool's CSV answer as rows, its # notes left out."""
    text = out if isinstance(out, str) else out.render("csv")
    return csv_records(text)
