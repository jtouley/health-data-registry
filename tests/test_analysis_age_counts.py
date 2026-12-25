"""age_adjust on counts by age group when no age-adjusted rate can be computed, and the Census years a missing rate
names.

Each of the three reasons gets the same qualified answer, never a refusal (ADR 0018): each age group's count as
published and the crude all-ages rate, with a first note saying which reason applies.

Synthetic records only (hard rule 5), on the real Lyme disease catalog entries and a two-state Census table.
"""

from __future__ import annotations

import dataclasses
import hashlib
from datetime import UTC, datetime
from pathlib import Path

import pytest

from health_data_registry import analysis
from health_data_registry.adapters import https_csv, with_document
from health_data_registry.query import Engine
from health_data_registry.registry import Registry
from health_data_registry.store import RawFetch, build_snapshot, write_ndjson
from tests.conftest import raw_fetch
from tests.csv_answer_helpers import rows_of as _rows
from tests.smoke.fixtures import CENSUS_URL
from tests.source_cdc_lyme_county_helpers import NOW, RECORDS, _lake
from tests.source_census_state_pop_age_helpers import DS as POP_AGE
from tests.source_census_state_pop_age_helpers import URL as POP_AGE_URL
from tests.source_census_state_pop_age_helpers import _csv_bytes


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


def _with_population_by_age(reg: Registry, eng: Engine) -> Engine:
    """The same lake with the Census population by the 2000 standard's age groups loaded too."""
    ds = reg.get(POP_AGE)
    body = _csv_bytes()
    fetch = RawFetch(
        POP_AGE_URL, body, hashlib.sha256(body).hexdigest(), datetime(2026, 12, 11, 12, tzinfo=UTC)
    )
    f = eng.lake.parent / f"{POP_AGE}.ndjson"
    write_ndjson(f, with_document(https_csv.records(ds.entry, body), fetch))
    build_snapshot(eng.lake, ds, [fetch], [f])
    return Engine(registry=reg, lake=eng.lake)


def _shown_instead(out: object) -> list[dict[str, str]]:
    """The qualified answer's rows: each age group's count as published (never a rate), and the crude rate."""
    rows = _rows(out)
    by_age = [r for r in rows if r["condition"].startswith("Lyme disease cases by age group")]
    assert by_age and all(
        r["rate_per_100k"] == "" and "no age-specific rate here" in r["flags"] for r in by_age
    )
    crude = [r for r in rows if r["age_group"] == "all ages"]
    assert crude and all("crude rate, not age-adjusted" in r["flags"] for r in crude)
    assert "refused:" not in str(out)
    return by_age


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
        v["rate_per_100k"] == "" and "no population by age group is loaded" in v["flags"]
        for v in by_age.values()
    )
    crude = [r for r in rows if r["age_group"] == "all ages"]
    assert crude and all(
        r["case_source"] == NOW and r["population_source"] == "census_county_pop" for r in crude
    )
    assert all("not age-adjusted" in r["flags"] and float(r["rate_per_100k"]) > 0 for r in crude)
    text = str(out)
    assert "No age-adjusted rate" in text and "What to do next:" in text and "Next step" not in text


def test_no_source_with_population_by_age_still_shows_the_counts_and_the_crude_rate(
    lake: tuple[Registry, Engine],
) -> None:
    """Reason 1: no source this server lists has population by age group at all."""
    reg, eng = lake
    bare = dataclasses.replace(reg, datasets={k: v for k, v in reg.datasets.items() if k != POP_AGE})
    out = analysis.age_adjust(
        bare, Engine(registry=bare, lake=eng.lake), condition="Lyme disease", location="Michigan", year=2023
    )
    by_age = _shown_instead(out)
    assert all("no source here has population by age group" in r["flags"] for r in by_age)
    assert "no source this server lists has population by age group" in str(out)


def test_population_by_age_not_loaded_here_names_why_and_the_next_step(lake: tuple[Registry, Engine]) -> None:
    """Reason 2: a population-by-age source is listed, but none is loaded for the place and year (here it is not
    in the lake, and the hub release doesn't host it): the refusal's own words and next step are passed on."""
    reg, eng = lake
    out = analysis.age_adjust(reg, eng, condition="Lyme disease", location="Michigan", year=2023)
    by_age = _shown_instead(out)
    assert all("no population by age group is loaded for this place and year" in r["flags"] for r in by_age)
    text = str(out)
    assert "no population by age group is loaded for Michigan in 2023" in text
    assert "The population by age this server lists covers:" in text


def test_age_groups_that_do_not_match_the_2000_standard_still_show_the_counts(
    lake: tuple[Registry, Engine],
) -> None:
    """Reason 3: population by age is loaded, but CDC's Lyme groups (0-19, 20+) aren't the 2000 US standard's."""
    reg, eng = lake
    out = analysis.age_adjust(
        reg, _with_population_by_age(reg, eng), condition="Lyme disease", location="Michigan", year=2023
    )
    by_age = _shown_instead(out)
    assert {r["age_group"] for r in by_age} == {"0-19", "20+", "Suppressed"}
    assert all("don't match the 2000 US standard population's" in r["flags"] for r in by_age)
    assert "its age groups (0-19, 20+, Suppressed) don't match the 2000 US standard population's" in str(out)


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
