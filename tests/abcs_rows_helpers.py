"""Made-up ABCs rows for the stored queries of the five Active Bacterial Core surveillance sources."""

from __future__ import annotations

from typing import Any


def abcs_row(
    bacteria: str, topic: str, viewby: str, viewby2: str | None, value: str, year: str = "2024"
) -> dict[str, Any]:
    """One made-up ABCs row: the five tables share their columns, and a rate is what the stored queries read."""
    return {
        "year": year, "bacteria": bacteria, "topic": topic, "viewby": viewby, "viewby2": viewby2,
        "units": "Per 100,000 population", "value": value,
    }  # fmt: skip


def abcs_overall(bacteria: str, topic: str = "Case rates", value: str = "7.0") -> list[dict[str, Any]]:
    """The overall row a stored query asks for, beside an earlier year and an age row it must leave out."""
    return [
        abcs_row(bacteria, topic, "Overall", None, value),
        abcs_row(bacteria, topic, "Overall", None, "1.0", year="2023"),
        abcs_row(bacteria, topic, "Age", "Overall", "99.0"),
    ]
