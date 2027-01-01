"""Every hand-off to an outside connector or public link, from every tool that makes one, asked with made-up patient
details: none of a name, town, date, age or record number is ever in it (hard rule 4)."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from urllib.parse import unquote_plus

import pytest

from health_data_registry import analysis, tools
from health_data_registry.query import Engine
from tests.breakdown_helpers import REG

PATIENT = "John Smith, a 63-year-old man from Ann Arbor, born 03/04/1961, MRN 0048213"
PRIVATE = ("John", "Smith", "Ann Arbor", "Ann+Arbor", "0048213", "1961", "03/04", "63-year", " 63 ")
# What marks a string as a call to make, or a link to open, outside this registry.
_OUTSIDE = (
    "connector:",
    "PubMed",
    "openalex.org",
    "pubmed.ncbi",
    "IHME GBD",
    "get_cause_burden(",
    "get_etiology(",
    "get_multi_location_trend(",
    "get_top_causes(",
    "search_works",
    "search_articles",
)


@pytest.fixture
def bare(tmp_path: Path) -> Engine:
    return Engine(registry=REG, lake=tmp_path, hub=None, fetch_at_run_time=False)


def _outside(out: Any) -> list[str]:
    """Every string of an answer that names a call or a link outside this registry."""
    said = re.findall(r'"((?:[^"\\]|\\.)*)"', json.dumps(out, default=str))
    return [unquote_plus(s) for s in said if any(mark in s for mark in _OUTSIDE)]


Ask = Callable[[Engine], Any]

QUESTIONS = (
    f"What has been published on measles? My patient is {PATIENT}.",
    f"Case reports of Scedosporium like {PATIENT}?",
    f"What therapy for Scedosporium should {PATIENT} get?",
    f"How many DALYs from a rare fever did {PATIENT} add?",
    f"Deaths from mucormycosis: {PATIENT}",
    f"Help me plan a study of measles in Michigan after seeing {PATIENT}.",
    f"Which risk factors predict hepatitis A death in {PATIENT}?",
)
CONDITIONS = (f"measles like {PATIENT}", f"Scedosporium {PATIENT}", f"DALYs of {PATIENT}", PATIENT)


def _asks() -> Iterator[Ask]:
    for q in QUESTIONS:
        yield lambda e, q=q: tools.suggest_datasets(REG, q, engine=e, fmt="json")
    for c in CONDITIONS:
        places = ["Ann Arbor", "Michigan"]
        yield lambda e, c=c: tools.find_prior_work(REG, e, condition=c, geography="Ann Arbor", fmt="json")
        yield lambda e, c=c: tools.find_prior_work(REG, e, condition=c, years="born 1961", fmt="json")
        yield lambda e, c=c: tools.find_prior_work(REG, e, condition=c, conference="ECCMID", fmt="json")
        yield lambda e, c=c: tools.search_datasets(REG, topic=c, fmt="json")
        yield lambda e, c=c, at=places: tools.get_series(REG, e, condition=c, locations=at, fmt="json")
        yield lambda e, c=c, at=places: tools.get_aligned_with_gbd(
            REG, e, condition=c, locations=at, fmt="json"
        )
        yield lambda e, c=c: analysis.get_rate(
            REG, e, condition=c, year=2023, locations=["Ann Arbor"], fmt="json"
        )
        yield lambda e, c=c: analysis.get_trend(REG, e, condition=c, location="Ann Arbor", fmt="json")


def test_no_patient_detail_reaches_any_outside_call_or_link(bare: Engine) -> None:
    seen = 0
    for ask in _asks():
        try:
            out = ask(bare)
        except Exception as e:  # noqa: BLE001 - a refusal raised is answered in the server's own plain words
            out = tools.refusal(e, "json")
        for line in _outside(out):
            seen += 1
            for private in PRIVATE:
                assert private not in line, f"{private!r} in: {line}"
    assert seen > 30  # the questions do reach the hand-offs
