"""Made-up rows for cdc_nndss_weekly's stored queries, and what each query says of them."""

from __future__ import annotations

from typing import Any

from tests.fixture_lake_helpers import fixture_records


def nndss_row(
    states: str, year: int, week: int, label: str, m3: str | None, flag: str | None = None
) -> dict[str, Any]:
    """One made-up NNDSS row: a summary area carries location2, a single jurisdiction location1."""
    row: dict[str, Any] = dict.fromkeys(fixture_records("cdc_nndss_weekly")[0])
    home = "location2" if "RESIDENTS" in states.upper() else "location1"
    return row | {
        "states": states, "year": str(year), "week": str(week), "label": label, "m3": m3, "m3_flag": flag, home: states,
        "m1_flag": "-", "m2_flag": "-", "m4_flag": "-",
    }  # fmt: skip


CAURIS, LEGIONELLOSIS = "Candida auris, clinical", "Legionellosis"
# CDC renamed its areas in 2025, so each place is there under both spellings.
RECORDS = [
    nndss_row("MICHIGAN", 2024, 51, CAURIS, "8"),
    nndss_row("MICHIGAN", 2024, 52, CAURIS, "9"),
    nndss_row("Michigan", 2025, 1, CAURIS, "2"),
    nndss_row("Michigan", 2025, 2, CAURIS, None, "-"),
    nndss_row("OHIO", 2024, 52, CAURIS, "12"),
    nndss_row("KANSAS", 2024, 29, CAURIS, "1"),
    nndss_row("KANSAS", 2024, 52, CAURIS, None, "-"),
    nndss_row("FLORIDA", 2024, 52, CAURIS, None, "N"),
    nndss_row("US RESIDENTS", 2024, 52, CAURIS, "21"),
    nndss_row("US RESIDENTS", 2024, 52, LEGIONELLOSIS, "70"),
    nndss_row("U.S. Residents", 2025, 1, LEGIONELLOSIS, "3"),
    nndss_row("MICHIGAN", 2024, 52, LEGIONELLOSIS, "5"),
]
EXPECTED = [
    [[2024, 52, 9], [2025, 1, 2]],
    [[2024, 52, 70], [2025, 1, 3]],
    [
        ["OHIO", 52, 12, None],
        ["MICHIGAN", 52, 9, None],
        ["KANSAS", 29, 1, None],
        ["FLORIDA", None, None, "N"],
    ],
]
