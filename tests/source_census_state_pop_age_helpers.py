"""Shared by tests/test_source_census_state_pop_age.py and the tests that import from it (moved out of that test module as-is)."""

from __future__ import annotations

import csv
import hashlib
import io
from datetime import UTC, datetime
from pathlib import Path

from health_data_registry.adapters import https_csv, with_document
from health_data_registry.registry import Registry, load_registry
from health_data_registry.store import RawFetch, build_snapshot, write_ndjson

DS = "census_state_pop_age"


URL = "https://www2.census.gov/programs-surveys/popest/datasets/2020-2025/state/asrh/sc-est2025-alldata6.csv"


HEADER = ["SUMLEV", "REGION", "DIVISION", "STATE", "NAME", "SEX", "ORIGIN", "RACE", "AGE", "ESTIMATESBASE2020",
          *(f"POPESTIMATE{y}" for y in range(2020, 2026))]  # fmt: skip


STATES = {"26": ("2", "3", "Michigan"), "39": ("2", "3", "Ohio")}


RACES = ("1", "2", "3", "4", "5", "6")


def pop(state: str, sex: int, origin: int, race: str, age: int, year: int) -> int:
    """A made-up estimate for one cell; totals (sex 0, origin 0) are the sums of their parts, as in the file."""
    if sex == 0:
        return sum(pop(state, s, origin, race, age, year) for s in (1, 2))
    if origin == 0:
        return sum(pop(state, sex, o, race, age, year) for o in (1, 2))
    base = 100 if state == "26" else 150
    return base + 7 * int(race) + 3 * sex + 5 * origin + (age % 13) + (year - 2020)


def _csv_bytes() -> bytes:
    buf = io.StringIO(newline="")
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(HEADER)
    for st, (region, division, name) in STATES.items():
        for sex in (0, 1, 2):
            for origin in (0, 1, 2):
                for race in RACES:
                    for age in range(86):
                        est = [pop(st, sex, origin, race, age, y) for y in range(2020, 2026)]
                        w.writerow(["040", region, division, st, name, sex, origin, race, age, est[0], *est])
    return buf.getvalue().encode("latin-1")


def expected(state: str, year: int, low: int, high: int | None) -> int:
    """Both sexes, every origin and race, over the single years of one age group."""
    ages = range(low, (85 if high is None else high) + 1)
    return sum(pop(state, 0, 0, race, age, year) for race in RACES for age in ages)


def _load(root: Path, lake: Path) -> Registry:
    reg = load_registry(root)
    ds = reg.get(DS)
    body = _csv_bytes()
    fetch = RawFetch(URL, body, hashlib.sha256(body).hexdigest(), datetime(2026, 12, 11, 12, 0, tzinfo=UTC))
    records = with_document(https_csv.records(ds.entry, body), fetch)
    f = lake.parent / f"{DS}.ndjson"
    write_ndjson(f, records)
    build_snapshot(lake, ds, [fetch], [f])
    return reg
