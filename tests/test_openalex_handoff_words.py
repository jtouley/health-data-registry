"""What a search sent to OpenAlex may carry (#1300): declared names and listed words, the years asked, a clear
surname. Made-up questions only."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import unquote_plus

import pytest

from health_data_registry import search_words, tools
from health_data_registry.query import Engine
from tests.breakdown_helpers import REG

PATIENT = ("John", "Smith", "Ann Arbor", "0048213", "MRN", "1961", "03/04", "63")


@pytest.fixture
def empty(tmp_path: Path) -> Engine:
    return Engine(registry=REG, lake=tmp_path, hub=None, fetch_at_run_time=False)


def _openalex(out: Any) -> str:
    assert isinstance(out, dict), out
    (line,) = [c for c in out.get("outside_registry", []) if "OpenAlex connector" in c]
    return unquote_plus(line)


@pytest.mark.parametrize(
    "question",
    [
        "My patient John Smith, a 63-year-old man from Ann Arbor, MRN 0048213, born 03/04/1961, has "
        "Scedosporium; what therapy should he get?",
        "What has been published on mucormycosis? John Smith of Ann Arbor (MRN 0048213, DOB 03/04/1961) has it.",
        "What predicts outcomes of a rare infection in John Smith, born 1961, Ann Arbor, MRN 0048213?",
    ],
)
def test_no_name_town_record_number_or_birth_date_reaches_the_search(empty: Engine, question: str) -> None:
    line = _openalex(tools.suggest_datasets(REG, question, engine=empty, fmt="json"))
    for private in PATIENT:
        assert private not in line, private
    assert line.count("leave out patient details") == 1


def test_a_condition_name_is_kept_whole_and_nothing_recognised_leaves_the_query_to_fill(
    empty: Engine,
) -> None:
    for condition in ("hepatitis A", "influenza A", "group A Streptococcus"):
        line = _openalex(tools.find_prior_work(REG, empty, condition=condition, fmt="json"))
        assert f"query='{condition}'".casefold() in line.casefold(), line
    line = _openalex(tools.find_prior_work(REG, empty, condition="Zzyzx fever of John Smith", fmt="json"))
    assert "search_works (first fill in query with the clinical terms" in line and "Zzyzx" not in line
    assert line.endswith("https://openalex.org/works")


@pytest.mark.parametrize(
    ("question", "asked"),
    [
        ("since 2020", (2020, None)),
        ("since March 2020", (2020, None)),
        ("after 2020", (2021, None)),
        ("before 2020", (None, 2019)),
        ("between 2018 and 2021", (2018, 2021)),
        ("from 2018 to 2021", (2018, 2021)),
        ("in 2019", (2019, 2019)),
        ("since 2015 and before 2019", (2015, 2018)),
        ("born 1961, DOB March 4, 1961, seen 03/04/2019, MRN 2019", (None, None)),
    ],
)
def test_years(question: str, asked: tuple[int | None, int | None]) -> None:
    assert search_words.years(f"Measles papers {question}?") == asked


@pytest.mark.parametrize(
    ("authors", "name"),
    [
        ("Ana Berg Jr.; Lee Wu", "Berg"),
        ("Smith JA; Lee B", "Smith"),
        ("Doe J", "Doe"),
        ("Jane Doe1,2, John Roe", "Doe"),
        ("Jane Doe^1, John Roe", "Doe"),
        ("Ana B. Berg", "Berg"),
        ("Ana Berg MD; Lee", None),
        ("Berg, Ana", None),
        ("Ana Van der Berg", None),
        ("", None),
    ],
)
def test_surname_only_from_a_clear_form(authors: str, name: str | None) -> None:
    assert search_words.surname(authors) == name


def test_one_numbered_list_and_no_search_for_a_plain_count(empty: Engine) -> None:
    out = tools.suggest_datasets(
        REG, "Which risk factors predict hepatitis A death?", engine=empty, fmt="json"
    )
    assert [c.split(". ")[0] for c in out["outside_registry"]] == [
        str(n) for n in range(1, len(out["outside_registry"]) + 1)
    ]
    assert len(out["outside_registry"]) > 1
    counted = tools.suggest_datasets(
        REG, "How many people completed latent tuberculosis therapy in Michigan?", engine=empty, fmt="json"
    )
    assert not any("OpenAlex" in c for c in counted.get("outside_registry", []))
