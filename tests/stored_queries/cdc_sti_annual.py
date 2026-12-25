"""Made-up rows for cdc_sti_annual's stored queries, and what each query says of them."""

from __future__ import annotations

from typing import Any

from tests.fixture_lake_helpers import fixture_records


def sti_row(member: str, year: str, **cells: str) -> dict[str, Any]:
    """One made-up STI Surveillance row, from the spreadsheet whose name starts with `member`."""
    row: dict[str, Any] = dict.fromkeys(("STI", "Sex", "Syphilis Stage", "Cases", "Rate"))
    first = fixture_records("cdc_sti_annual")[0]
    return (
        row
        | {k: first[k] for k in ("document_url", "document_sha256", "document_retrieved_at")}
        | {"data_file": f"Public Spreadsheets/{member} (US 2015-2024).xlsx", "Year": year}
        | cells
    )


CASES_BY_YEAR, GC_RATES = "STI - Cases by Year", "GC - Rates by Sex"
WOMEN, MEN = (f"Syphilis - Cases {who} by Stage and Year" for who in ("Women", "Men"))
RECORDS = [
    sti_row(CASES_BY_YEAR, "2019", STI="Chlamydia", Cases="1"),
    sti_row(CASES_BY_YEAR, "2024*", STI="Chlamydia", Cases="20"),
    sti_row(CASES_BY_YEAR, "2020", STI="Chlamydia", Cases="10"),
    sti_row(GC_RATES, "2020", STI="Gonorrhea", Sex="Women", Rate="3.5"),
    sti_row(GC_RATES, "2020", STI="Gonorrhea", Sex="Men", Rate="4.5"),
    sti_row("CT - Rates by Sex", "2020", STI="Chlamydia", Sex="Men", Rate="9.5"),
    sti_row(WOMEN, "2020", Sex="Female", Cases="7", **{"Syphilis Stage": "Primary and secondary"}),
    sti_row(MEN, "2020", Sex="Male", Cases="8", **{"Syphilis Stage": "Primary and secondary"}),
]
EXPECTED = [
    [["Chlamydia", "2020", 10], ["Chlamydia", "2024*", 20]],
    [["Men", "2020", 4.5], ["Women", "2020", 3.5]],
    [["Primary and secondary", "2020", 7]],
]
