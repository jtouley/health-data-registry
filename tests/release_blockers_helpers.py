"""Shared by tests/test_release_blockers.py and the tests that import from it (moved out of that test module as-is)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from health_data_registry.query import Engine
from health_data_registry.registry import Registry
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import raw_fetch
from tests.smoke.fixtures import CENSUS, CENSUS_URL, NNDSS, NNDSS_URL, nndss

CLIN = "Candida auris, clinical"


SCREEN = "Candida auris, screening"


LEGIO = "Legionellosis"


def census(state: str, fips: str, year: int, pop: str) -> dict[str, Any]:
    return {"SUMLEV": "040", "REGION": "1", "DIVISION": "2", "STATE": fips, "COUNTY": "000", "STNAME": state,
            "CTYNAME": state, "YEAR": str(year), "POPESTIMATE": pop}  # fmt: skip


def weeks(area: str, label: str, year: int, counts: list[int | None], *, summary: bool = False) -> list[Any]:
    """Weekly rows 1..n with a running total; None is a week the publisher left empty with '-'."""
    out, total = [], 0
    for w, c in enumerate(counts, start=1):
        total += c or 0
        out.append(
            nndss(
                area,
                label,
                year,
                w,
                m1=None if c is None else str(c),
                m3=str(total),
                flag="-",
                summary=summary,
            )
        )
    return out


NNDSS_ROWS: list[dict[str, Any]] = [
    # New Jersey 2024: '-' in every week, both the weekly count and the running total (no number at all).
    *(nndss("NEW JERSEY", CLIN, 2024, w, flag="-") for w in (50, 51, 52)),
    *(nndss("NEW JERSEY", CLIN, 2023, w, flag="-") for w in (50, 51, 52)),
    nndss("NEW JERSEY", CLIN, 2022, 52, m3="4"),
    nndss("New Jersey", CLIN, 2025, 52, m3="6"),
    nndss("New Jersey", SCREEN, 2025, 52, m3="9"),  # CDC publishes both C. auris labels every week
    nndss("NEW JERSEY", CLIN, 2021, 52, m3="5"),
    # Michigan 2024, clinical and screening, at year end.
    nndss("MICHIGAN", CLIN, 2024, 52, m1="2", m3="21"),
    nndss("MICHIGAN", SCREEN, 2024, 52, m1="3", m3="57"),
    nndss("MICHIGAN", SCREEN, 2023, 52, m1="3", m3="40"),
    nndss("MICHIGAN", SCREEN, 2022, 52, m1="3", m3="30"),
    nndss("MICHIGAN", SCREEN, 2021, 52, m1="3", m3="20"),
    # Total rows beside the states, for the same label and week.
    nndss("US RESIDENTS", CLIN, 2024, 52, m1="40", m3="400", summary=True),
    nndss("EAST NORTH CENTRAL", CLIN, 2024, 52, m1="10", m3="100", summary=True),
    nndss("TOTAL", CLIN, 2024, 52, m1="41", m3="401", summary=True),
    # Legionellosis in Ohio, weeks 1-20 of 2019-2024, for the weekly sums and the signal check. In 2024 week 16 is
    # '-' and week 21 is the year's last published week: its year-to-date count (51) is larger than the sum of the
    # year's weeks (39), because 12 late reports reached only the running total.
    *(r for y in range(2019, 2024) for r in weeks("OHIO", LEGIO, y, [2] * 20)),
    *weeks("OHIO", LEGIO, 2024, [2] * 15 + [None] + [2] * 4),
    nndss("OHIO", LEGIO, 2024, 21, m1="1", m3="51"),
    *weeks("US RESIDENTS", LEGIO, 2024, [9] * 21, summary=True),
    # Legionellosis in Michigan, weeks 1-20 of 2019-2024, with '-' in 2022 week 14: a historical 4-week period
    # with a week that has no number, for check_signal's second row.
    *(r for y in (2019, 2020, 2021, 2023, 2024) for r in weeks("MICHIGAN", LEGIO, y, [3] * 20)),
    *weeks("MICHIGAN", LEGIO, 2022, [3] * 13 + [None] + [3] * 6),
    # Animal rabies in Michigan, and Legionellosis in New York State (which excludes New York City).
    nndss("MICHIGAN", "Rabies, Animal", 2024, 52, m1="1", m3="30"),
    nndss("NEW YORK", LEGIO, 2024, 52, m1="1", m3="50"),
]


CENSUS_ROWS = (
    [census("New Jersey", "34", y, "900000") for y in (2021, 2022, 2023, 2024, 2025)]
    + [census("Michigan", "26", y, "1000000") for y in (2021, 2022, 2023, 2024)]
    + [census("Ohio", "39", 2024, "1200000"), census("New York", "36", 2024, "2000000")]
)


def _lake(tmp_path: Path, reg: Registry, nndss_rows: list[dict[str, Any]]) -> Engine:
    lake = tmp_path / "lake"
    lake.mkdir()
    for ds_id, url, rows in ((NNDSS, NNDSS_URL, nndss_rows), (CENSUS, CENSUS_URL, CENSUS_ROWS)):
        f = tmp_path / f"{ds_id}.ndjson"
        write_ndjson(f, rows)
        build_snapshot(lake, reg.get(ds_id), [raw_fetch(url, rows)], [f])
    return Engine(registry=reg, lake=lake, hub=None, fetch_at_run_time=False)


def rows(out: Any) -> list[dict[str, Any]]:
    assert isinstance(out, dict) and "rows" in out, out
    return [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]
