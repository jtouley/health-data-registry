"""Shared by tests/test_source_cdc_haicviz_isa.py and the tests that import from it (moved out of that test module as-is)."""

from __future__ import annotations

DS = "cdc_haicviz_isa"


BUG = "Invasive Staphylococcus aureus"


def _row(year: str, topic: str, viewby: str, series: str, value: str | None) -> dict[str, str]:
    row = {"yearname": year, "topic": topic, "viewby": viewby, "series": series}
    return row if value is None else {**row, "value": value}


RECORDS = [
    _row("2020", "Case rates", "All cases", "All cases", "20.1"),
    _row("2021", "Case rates", "All cases", "All cases", "19.0"),
    _row("2021", "Death rates", "All cases", "All cases", "3.2"),
    _row("2021", "Case rates", "Age", "All cases", "19.0"),
    _row("2021", "Case rates", "Age", "> 65 years", "55.0"),
    _row("2021", "Case rates", "Epi class", "Hospital-onset", "2.5"),
    _row("2021", "Case rates", "Dialysis", "Dialysis", "1900.0"),
    _row("2021", "Syndromes", "Syndromes", "Non-bloodstream infection", "0.12"),
    _row("2021", "Case rates", "Age", "1 year", None),
]
