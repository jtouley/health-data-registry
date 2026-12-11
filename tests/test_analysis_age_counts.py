"""age_adjust with counts by age group but no population by age group, and the Census years a missing rate names.

Synthetic records only (hard rule 5), on the real Lyme disease catalog entries and a two-state Census table.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from health_data_registry import analysis
from health_data_registry.query import Engine
from health_data_registry.registry import Registry
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import raw_fetch
from tests.smoke.fixtures import CENSUS_URL
from tests.test_source_cdc_lyme_county import NOW, RECORDS, _lake, _rows


@pytest.fixture
def lake(tmp_path: Path) -> tuple[Registry, Engine]:
    reg, _, lake = _lake(tmp_path, RECORDS)
    pop = [
        {"SUMLEV": "040", "REGION": "2", "DIVISION": "3", "STATE": st, "COUNTY": "000", "STNAME": name,
         "CTYNAME": name, "YEAR": str(y), "POPESTIMATE": "10000000"}
        for y in (2020, 2021, 2022, 2023)
        for st, name in (("26", "Michigan"), ("39", "Ohio"))
    ]  # fmt: skip
    f = tmp_path / "census.ndjson"
    write_ndjson(f, pop)
    build_snapshot(lake, reg.get("census_county_pop"), [raw_fetch(CENSUS_URL, pop)], [f])
    return reg, Engine(registry=reg, lake=lake)


def test_age_adjust_without_population_by_age_gives_counts_by_age_and_the_crude_rate(
    lake: tuple[Registry, Engine],
) -> None:
    reg, eng = lake
    out = analysis.age_adjust(reg, eng, condition="Lyme disease", location="Michigan", year=2023)
    rows = _rows(out)
    by_age = {r["age_group"]: r for r in rows if r["condition"].startswith("Lyme disease cases by age group")}
    # Each age group's count as published, never added up and never given a rate.
    assert {k: float(v["cases"]) for k, v in by_age.items()} == {"0-19": 2.0, "20+": 3.0, "Suppressed": 1.0}
    assert all(
        v["rate_per_100k"] == "" and "no population by age group" in v["flags"] for v in by_age.values()
    )
    crude = [r for r in rows if r["age_group"] == "all ages"]
    assert crude and all(
        r["case_source"] == NOW and r["population_source"] == "census_county_pop" for r in crude
    )
    assert all("not age-adjusted" in r["flags"] and float(r["rate_per_100k"]) > 0 for r in crude)
    text = str(out)
    assert "No age-adjusted rate" in text and "Next step" in text


def test_a_year_before_the_census_estimates_says_which_years_they_cover(
    lake: tuple[Registry, Engine],
) -> None:
    reg, eng = lake
    [row] = _rows(analysis.get_rate(reg, eng, condition="Lyme disease", locations=["Michigan"], year=2007))
    assert row["rate_per_100k"] == ""
    assert (
        "no Census population estimate for 2007 (the Census estimates loaded here cover 2020-2023)"
        in row["flags"]
    )
    # Each computed row names its denominator and its interval method.
    rows = _rows(analysis.get_rate(reg, eng, condition="Lyme disease", locations=["Michigan"], year=2023))
    assert rows and all(
        "count / Census July 1 population" in r["computed"] and "Garwood" in r["computed"] for r in rows
    )
