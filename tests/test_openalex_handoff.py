"""The hand-off to the OpenAlex connector (#1300): the exact call wherever this collection's papers and abstracts
can't answer alone, a link for someone without the connector, and none beside a plain figure. Synthetic rows."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from health_data_registry import private, tools
from health_data_registry.query import Engine
from health_data_registry.server import INSTRUCTIONS
from tests import source_cdc_abcs_group_a_strep_helpers as gas
from tests.breakdown_helpers import REG, _engine
from tests.private_store_helpers import a_row


@pytest.fixture
def papers(tmp_path: Path) -> Engine:
    row = a_row(
        "10.1093/ofid/ofad500.001",
        year=2023,
        title="1445. Screening for Candida auris: a Hospital (ICU) Report",
        authors="Ana Berg Jr.; Lee Wu",
        condition_tags="candida_auris",
    )
    private.write_rows(tmp_path, REG.get("idweek_abstracts"), "year=2023", [row], complete=True)
    return Engine(registry=REG, lake=tmp_path, hub=None, fetch_at_run_time=False)


def _calls(out: Any) -> list[str]:
    assert isinstance(out, dict), out
    return list(out.get("outside_registry", []))


def test_a_found_abstract_gets_the_wider_search_and_its_follow_on(papers: Engine) -> None:
    search, followed = _calls(tools.find_prior_work(REG, papers, condition="Candida auris", fmt="json"))
    assert search.startswith("1. OpenAlex connector: search_works(query=")
    assert "query='Candida auris'" in search and "leave out patient details" in search
    assert "https://openalex.org/works?search=" in search
    assert (
        "query='Screening for Candida auris a Hospital ICU Report', "
        "raw_filter='raw_author_name.search:Berg', from_year=2023, "
        "types=['article', 'preprint', 'review', 'letter'])" in followed
    )
    assert "If nothing is found: the paper may have a new title: run it again with query=" in followed


def test_nothing_matched_and_a_meeting_not_held_still_give_the_search(papers: Engine) -> None:
    for asked in (
        {"condition": "nocardia", "years": "2023"},
        {"condition": "nocardia", "years": "2023", "conference": "ECCMID"},
        {"condition": "nocardia", "years": "2001"},
    ):
        out = tools.find_prior_work(REG, papers, fmt="json", **asked)
        (only,) = _calls(out)
        assert "search_works(query='nocardia', from_year=" in only, asked
    text = tools.find_prior_work(REG, papers, condition="nocardia", conference="ECCMID")
    assert isinstance(text, str) and "OpenAlex connector: search_works(query='nocardia')" in text


def test_a_count_that_answers_itself_gets_no_search(papers: Engine) -> None:
    asked = {"condition": "Candida auris", "conference": "IDWeek", "years": "2023", "count_by": ["year"]}
    assert _calls(tools.find_prior_work(REG, papers, fmt="json", **asked)) == []


def test_a_literature_question_and_a_question_no_source_fits_get_the_search(papers: Engine) -> None:
    for question in (
        "What has been published on Candida auris in transplant recipients?",
        "What outcomes follow Scedosporium infection in lung transplant patients?",
        "Which risk factors predict death after scedosporiosis?",
        "Does isavuconazole work for mucormycosis?",
        "Scedosporium in lung transplant patients",
    ):
        out = tools.suggest_datasets(REG, question, engine=papers, fmt="json")
        assert any("OpenAlex connector: search_works(" in c for c in _calls(out)), question


def test_a_question_a_source_fits_gets_no_search(tmp_path: Path) -> None:
    served = _engine(tmp_path, {gas.DS: gas.RECORDS})
    out = tools.suggest_datasets(REG, f"How many {gas.BUG} cases were reported?", engine=served, fmt="json")
    assert any(row[1] != "no" for row in out["rows"])  # a source that may answer it
    assert not any("OpenAlex" in c for c in _calls(out))


def test_a_count_of_a_listed_condition_no_source_fits_gets_no_search(papers: Engine) -> None:
    out = tools.suggest_datasets(REG, "Legionellosis in Michigan counties 1950?", engine=papers, fmt="json")
    assert not any("OpenAlex" in c for c in _calls(out))


def test_the_instructions_say_how_to_add_openalex_once_and_go_on() -> None:
    for said in (
        "say once per chat what OpenAlex adds",
        "Settings, then Connectors, then OpenAlex; a free account",
        "https://openalex.org/works?search=",
        "Never stop for it or repeat it",
        "leave out patient details",
    ):
        assert said in INSTRUCTIONS
    for tool in ("claim_author_profile", "submit_curations", "list_my_curations", "get_my_account"):
        assert tool not in INSTRUCTIONS
