"""Made-up rows for cdc_nssp_ed_trajectories's stored queries, and what each query says of them."""

from __future__ import annotations

from typing import Any

from tests.fixture_lake_helpers import fixture_records


def ed_row(week: str, place: str, source: str, county: str, fips: str, **percents: str) -> dict[str, Any]:
    """One made-up NSSP emergency department row; a county row carries its Health Service Area."""
    row: dict[str, Any] = dict.fromkeys(fixture_records("cdc_nssp_ed_trajectories")[0])
    return row | {"week_end": week, "geography": place, "trend_source": source, "county": county, "fips": fips,
                  "hsa": county, "hsa_counties": county, "hsa_nci_id": fips, "buildnumber": week} | percents  # fmt: skip


RECORDS = [
    ed_row("2024-11-02", "Michigan", "State", "All", "26000", percent_visits_influenza="1.5"),
    ed_row("2024-11-09", "Michigan", "State", "All", "26000", percent_visits_influenza="2.5"),
    # Ohio's counties have no COVID-19 percent in the latest week; an older week's doesn't count.
    ed_row("2024-11-02", "Ohio", "HSA", "Toy", "39001", percent_visits_covid="1.0"),
    ed_row("2024-11-09", "Ohio", "HSA", "Toy", "39001"),
    ed_row("2024-11-09", "Michigan", "HSA", "Toy", "26001", percent_visits_covid="0.0"),
]
EXPECTED = [
    [["2024-11-09", 2.5], ["2024-11-02", 1.5]],
    [["Ohio"]],
]
