"""Shared by tests/test_source_cdc_haicviz_mugsi.py and the tests that import from it (moved out of that test module as-is)."""

from __future__ import annotations

DS = "cdc_haicviz_mugsi"


def _row(year: str, organism: str, topic: str, viewby: str, series: str, value: str | None) -> dict[str, str]:
    row = {"yearname": year, "organism": organism, "topic": topic, "viewby": viewby, "series": series}
    return row if value is None else {**row, "value": value}


RECORDS = [
    _row("2021", "CRE", "Case Rates", "All cases", "All cases", "6.1"),
    _row("2022", "CRE", "Case Rates", "All cases", "All cases", "6.4"),
    _row("2022", "CRE", "Death Rates", "All cases", "All cases", "0.4"),
    _row("2022", "CRE", "Case Rates", "Culture source", "All cases", "6.4"),
    _row("2022", "CRE", "Case Rates", "Culture source", "Urine", "4.1"),
    _row("2022", "CRE", "Case Rates", "Age", "80+ years", "30.2"),
    _row("2022", "CRAB", "Case Rates", "All cases", "All cases", "2.3"),
    _row("2022", "CRAB", "Death Rates", "All cases", "All cases", "0.3"),
    _row("2022", "CRAB", "Case Rates", "Sex", "Male", None),
]
