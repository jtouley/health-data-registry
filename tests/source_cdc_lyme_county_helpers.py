"""Shared by tests/test_source_cdc_lyme_county.py and the tests that import from it (moved out of that test module as-is)."""

from __future__ import annotations

import csv
import io
from pathlib import Path
from typing import Any

from health_data_registry.query import Engine
from health_data_registry.registry import Registry, load_registry
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import raw_fetch

ROOT = Path(__file__).resolve().parents[1]


NOW, MID, OLD = "cdc_lyme_county", "cdc_lyme_county_2008_2021", "cdc_lyme_county_1992_2007"


SOCRATA_ID = {NOW: "x5j9-wybp", MID: "qtbi-xd4i", OLD: "84rx-ksgd"}


def _rec(year: int, state: str, fips: str, status: str, sex: str, age: str, n: int | None) -> dict[str, str]:
    r = {
        "year": str(year),
        "state": state,
        "fips": fips,
        "case_status": status,
        "sex": sex,
        "age_cat_yrs": age,
    }
    if n is not None:  # Socrata leaves out a field it has no value for
        r["frequency"] = str(n)
    return r


RECORDS = {
    NOW: [
        _rec(2023, "MI", "26163", "Confirmed", "Female", "20+", 3),
        _rec(2023, "MI", "26163", "Probable", "Male", "0-19", 2),
        _rec(2023, "MI", "Suppressed", "Probable", "Suppressed", "Suppressed", 1),
        # An unknown state with a known county: counts in the nation only, never moved to Michigan by its code.
        _rec(2023, "Unknown", "26005", "Confirmed", "Unknown", "Unknown", 4),
        _rec(2023, "Suppressed", "Suppressed", "Probable", "Female", "20+", 5),
    ],
    MID: [
        _rec(2021, "OH", "39001", "Confirmed", "Female", "20+", None),
        _rec(2021, "MI", "26163", "Confirmed", "Male", "20+", 7),
        _rec(2021, "MI", "26163", "Probable", "Male", "20+", 6),
    ],
    OLD: [
        _rec(2007, "MI", "26163", "Confirmed", "Female", "20+", 8),
        _rec(1992, "PA", "42  .", "Confirmed", "Unknown", "Unknown", 9),
    ],
}


def _lake(tmp_path: Path, records: dict[str, list[dict[str, str]]]) -> tuple[Registry, Engine, Path]:
    reg = load_registry(ROOT)
    lake = tmp_path / "lake"
    lake.mkdir()
    for ds, rows in records.items():
        f = tmp_path / f"{ds}.ndjson"
        write_ndjson(f, rows)
        url = f"https://data.cdc.gov/resource/{SOCRATA_ID[ds]}.json"
        build_snapshot(lake, reg.get(ds), [raw_fetch(url, rows)], [f])
    return reg, Engine(registry=reg, lake=lake), lake


def _rows(out: Any) -> list[dict[str, str]]:
    text = out if isinstance(out, str) else out.render("csv")
    return list(csv.DictReader(line for line in io.StringIO(text) if not line.startswith("#")))
