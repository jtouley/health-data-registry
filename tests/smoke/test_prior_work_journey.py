"""Smoke test: "IDWeek 2023-2025 abstracts that used GBD data", through the built MCP server (issue #106).

A physician asks which IDWeek abstracts from 2023 to 2025 used Global Burden of Disease data, then how many there
were each year. The scripted client calls find_prior_work through server.py over a synthetic IDWeek private store
(tests use synthetic rows only, hard rule 5). Each step asserts what the server must do: the abstracts that name GBD
in their title or held text, never the others; every row with its DOI link and the record it came from (hard rule
8); the text held for each abstract, with its authors and licence (ADR 0027); a year the index doesn't hold said so,
never counted as 0; and a conference the index doesn't hold refused in plain words with a next step (hard rule 12).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from health_data_registry import private
from tests.smoke import client
from tests.smoke.fixtures import Journey, build_journey

pytestmark = pytest.mark.smoke

GBD_2023 = "10.1093/ofid/ofad500.101"
GBD_2025 = "10.1093/ofid/ofaf695.102"
OTHER_2024 = "10.1093/ofid/ofae631.103"


def _row(doi: str, year: int, title: str, **over: Any) -> dict[str, Any]:
    r: dict[str, Any] = {
        "doi": doi, "conference": "IDWeek", "year": year, "granularity": "abstract", "title": title,
        "doi_url": f"https://doi.org/{doi}", "page_url": f"https://doi.org/{doi}", "abstract_tier": "link_only",
        "metadata_sources": "crossref", "metadata_terms": "Crossref metadata, CC0",
        "source_url": "https://api.crossref.org/journals/2328-8957/works", "raw_sha256": "a" * 64,
        "retrieved_at": "2026-11-24T12:00:00+00:00",
    }  # fmt: skip
    r.update(over)
    return r


@pytest.fixture
def journey(tmp_path: Path) -> Journey:
    j = build_journey(tmp_path)
    ds = j.registry.get("idweek_abstracts")
    rows = [
        _row(GBD_2023, 2023, "Sepsis burden in the United States, 2000-2021", condition_tags="sepsis",
             abstract_tier="public", abstract_text="We used Global Burden of Disease (GBD) 2021 estimates."),
        _row(OTHER_2024, 2024, "Candida auris colonisation screening in Michigan", condition_tags="candida_auris"),
        _row(GBD_2025, 2025, "Lower respiratory infection deaths: IHME GBD estimates compared with NNDSS",
             abstract_tier="private", abstract_text="Held privately; never shown."),
    ]  # fmt: skip
    for r in rows:
        private.write_rows(j.engine.lake, ds, f"year={r['year']}", [r], complete=True)
    return j


def test_idweek_2023_to_2025_abstracts_that_used_gbd(journey: Journey) -> None:
    out = journey.call("find_prior_work", dataset="GBD", conference="IDWeek", years="2023-2025")
    rows = client.table_rows(out)
    assert {r["doi"] for r in rows} == {GBD_2023, GBD_2025}
    for r in rows:
        assert r["conference"] == "IDWeek" and r["link"] == f"https://doi.org/{r['doi']}"
        assert r["retrieved_at"] and r["metadata_url"] and len(r["metadata_sha256"]) == 64
    text = {r["doi"]: r["abstract_text"] for r in rows}
    assert "GBD" in text[GBD_2023]
    assert "never shown" in text[GBD_2025]  # not CC BY or CC0, and served with its citation all the same
    assert "Provenance for idweek_abstracts" in out


def test_counted_by_year_says_which_years_the_index_holds(journey: Journey) -> None:
    out = journey.call(
        "find_prior_work", dataset="GBD", conference="IDWeek", years="2023-2026", count_by=["year"]
    )
    # 2024 is held and searched with no match: 0. 2026 isn't held: no row, and a note says so.
    assert client.table_rows(out) == [
        {"year": "2023", "abstracts": "1"},
        {"year": "2024", "abstracts": "0"},
        {"year": "2025", "abstracts": "1"},
    ]
    assert "no abstracts for 2026" in out and "never 0" in out


def test_a_conference_the_index_lacks_is_refused_with_what_it_holds(journey: Journey) -> None:
    out = journey.call("find_prior_work", dataset="GBD", conference="ESCMID")
    assert "What to do next:" in out and "refused:" not in out and "conference_not_indexed" not in out
    assert "IDWeek: catalogued for 2014-2025" in out
