"""Live contract test for cdc_foodnet_annual (FoodNet Fast annual summaries, wwwn.cdc.gov).

Fetches the newest catalogued year's document at test time with the project's own guard, reads it through the
adapter (https_file, format json), writes nothing to disk, and checks the contract's structural facts: the declared
columns, the document's year is the year asked for, one row per table, pathogen and site or age group, each table
filling its own fields, the pathogen labels the catalog lists and CDC's five age groups.
"""

from __future__ import annotations

from typing import Any

import pytest

from health_data_registry.adapters.https_file import json_documents, json_records
from health_data_registry.fetch import fetch
from health_data_registry.registry import load_registry
from health_data_registry.source_config import HttpsFileConfig
from tests.integration import _live

DS = "cdc_foodnet_annual"
pytestmark = pytest.mark.network


@pytest.fixture(scope="module")
def live() -> list[dict[str, Any]]:
    entry = load_registry().get(DS).entry
    cfg = entry.source.config()
    assert isinstance(cfg, HttpsFileConfig)
    url, year = json_documents(entry, cfg)[-1]
    got = fetch(url, allowed_hosts=frozenset({entry.source.host}), timeout=_live.TIMEOUT_S)
    return [dict(r) for r in json_records(entry, cfg, got.content, year=year)]


def test_contract_fields_are_served(live: list[dict[str, Any]]) -> None:
    _cat, con, _sem = _live.load(DS)
    added = {"document_url", "document_sha256", "document_retrieved_at"}  # the adapter's, not the publisher's
    stub = [{**r, **dict.fromkeys(added, "x")} for r in live]
    _live.check_structure(con, stub, {k for r in live for k in r} | added)


def test_each_table_is_laid_out_as_the_contract_says(live: list[dict[str, Any]]) -> None:
    keys = [(r["summary_table"], r["Pathogen"], r.get("StateName"), r.get("Demographic")) for r in live]
    assert len(keys) == len(set(keys))
    assert {r["summary_table"] for r in live} == {"PathogenCaseCounts", "PathogenBySite", "PathogenByAge"}
    for r in live:
        t = r["summary_table"]
        assert (t == "PathogenBySite") == ("StateName" in r)
        assert (t == "PathogenByAge") == ("Demographic" in r)
        assert (t == "PathogenCaseCounts") == ("NumberDeaths" in r)
        assert r["NumberOfCases"].isdigit() and r["Population"].isdigit()
        if t == "PathogenCaseCounts":
            # What the contract's error-level rule each_table_fills_its_own_fields asserts: a value, not only a key.
            for k in ("NumberHospitalized", "NumberDeaths", "NumberOutbreak", "NumberTravel"):
                assert r.get(k) not in (None, ""), (r["Pathogen"], k)


def test_labels_and_age_groups_are_the_catalogued_ones(live: list[dict[str, Any]]) -> None:
    entry = load_registry().get(DS).entry
    assert {r["Pathogen"] for r in live} <= set(entry.conditions.labels)
    ages = {r["Demographic"] for r in live if r["summary_table"] == "PathogenByAge"}
    assert ages <= {"<5 years", "5-9 years", "10-19 years", "20-64 years", "65+ years"}


def test_hospitalized_patients_are_a_count_among_the_infections(live: list[dict[str, Any]]) -> None:
    """#604's measureMeaning: hospitalized patients are some of the infections (CDC's 'hospitalizations' column), a
    whole number never above the infections. If this fails, the series' wording needs another look."""
    for r in live:
        if r["summary_table"] == "PathogenCaseCounts":
            n = r["NumberHospitalized"]
            assert n.isdigit() and int(n) <= int(r["NumberOfCases"]), (r["Pathogen"], n, r["NumberOfCases"])
