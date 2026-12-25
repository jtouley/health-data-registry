"""PubMed case reports (ADR 0031): the E-utilities type, its harvest into the private store, and how find_prior_work
and suggest_datasets use it. Synthetic records only."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from health_data_registry import eutils_harvest, private, tools
from health_data_registry.adapters import eutils
from health_data_registry.query import Engine
from health_data_registry.registry import Registry
from tests.private_store_helpers import a_row
from tests.pubmed_helpers import SOURCE, FakePubmed, article, article_set, search_answer

QUESTION = "Are there published case reports of Bartonella endocarditis in a 45-year-old man?"


def _harvest(catalogue: Registry, lake: Path, records: dict[str, tuple[int, str]], year: int = 2024) -> Any:
    fake = FakePubmed(records)
    return eutils_harvest.harvest(catalogue, lake, catalogue.get(SOURCE), year, get=fake), fake


def _engine(catalogue: Registry, lake: Path) -> Engine:
    return Engine(registry=catalogue, lake=lake, hub=None, fetch_at_run_time=False)


def _named(out: Any) -> list[dict[str, Any]]:
    """An answer's rows by column name."""
    columns = out["columns"]
    return [{name: row[i] for i, name in enumerate(columns)} for row in out["rows"]]


def test_a_record_is_read_as_pubmed_sends_it() -> None:
    [r] = eutils.parse_records(article_set(article("1")))
    assert r.title == "A synthetic Bartonella case."
    assert r.abstract_text == "CASE: A synthetic patient.\nPlain part."
    assert r.authors == "Ann Doe; Synthetic Group"
    assert (r.year, r.published, r.doi) == (2024, "2024 Jan", "10.5555/synthetic.1")
    assert r.mesh_headings == "Endocarditis, Bacterial / microbiology"
    assert r.corrections == "ErratumIn: Synth J. 2025"
    assert r.copyright_notice == "Synthetic notice."


def test_a_free_text_date_gives_its_first_year_and_a_dateless_record_none() -> None:
    [a, b] = eutils.parse_records(
        article_set(article("1", medline_date="1998 Dec-1999 Jan"), article("2", year=None))
    )
    assert (a.year, a.published) == (1998, "1998 Dec-1999 Jan")
    assert b.year is None


@pytest.mark.parametrize(
    "content",
    [
        b"<html>busy</html>",
        b"not xml",
        b'<!DOCTYPE x [<!ENTITY a "b">]><PubmedArticleSet>&a;</PubmedArticleSet>',
    ],
)
def test_an_answer_that_is_not_pubmed_xml_is_refused(content: bytes) -> None:
    with pytest.raises(eutils.EutilsLayoutError):
        eutils.parse_records(content)


def test_a_search_error_is_refused() -> None:
    with pytest.raises(eutils.EutilsLayoutError):
        eutils.parse_search(b'{"esearchresult": {"ERROR": "Search Backend failed"}}')
    assert eutils.parse_search(search_answer(["1"], 9)) == (9, ["1"])


def test_a_selection_too_large_for_one_search_is_split_by_creation_date() -> None:
    created = {str(n): date(1990 + n, 1, 1) for n in range(10)}

    def search(term: str, limit: int) -> tuple[int, list[str]]:
        found = list(created)
        if "[crdt]" in term:
            first, last = (date.fromisoformat(p.replace("/", "-")) for p in term.split('"')[1:4:2])
            found = [i for i, d in created.items() if first <= d <= last]
        return len(found), found[:limit]

    assert sorted(eutils.all_ids(search, "x", 3)) == sorted(created)
    assert eutils.all_ids(search, "x", 10) == list(created)


def test_a_part_that_cannot_be_split_stops_the_read() -> None:
    def search(term: str, limit: int) -> tuple[int, list[str]]:
        return 5, ["1", "2"]

    with pytest.raises(eutils.EutilsLayoutError):
        eutils.all_ids(search, "x", 2)


def test_no_request_names_a_person(catalogue: Registry, tmp_path: Path) -> None:
    _, fake = _harvest(catalogue, tmp_path, {"1": (2024, article("1"))})
    for url in fake.asked:
        assert urlsplit(url).hostname == "eutils.ncbi.nlm.nih.gov"
        assert not {"email", "tool", "api_key"} & set(parse_qs(urlsplit(url).query))


def test_a_year_is_stored_and_a_record_stays_in_one_year(catalogue: Registry, tmp_path: Path) -> None:
    ds = catalogue.get(SOURCE)
    records = {"1": (2024, article("1")), "2": (2024, article("2", year="2025"))}
    summary, _ = _harvest(catalogue, tmp_path, records)
    assert (summary.selected, summary.rows, summary.other_year, summary.complete) == (2, 1, 1, True)
    assert [k for k in private.stored_rows(tmp_path, ds, "year=2024")] == [("1",)]
    # PubMed changes record 1's journal date: it moves, and is never held twice.
    _harvest(catalogue, tmp_path, {"1": (2025, article("1", year="2025"))}, 2025)
    assert private.stored_rows(tmp_path, ds, "year=2024") == {}
    assert private.is_complete(tmp_path, ds, "year=2024")


def test_a_year_with_an_id_that_gives_no_record_is_not_complete(catalogue: Registry, tmp_path: Path) -> None:
    class Missing(FakePubmed):
        def __call__(self, url: str, *args: Any, **kwargs: Any) -> Any:
            if "esearch" in url:
                self.records.setdefault("9", (2024, ""))
            return super().__call__(url)

    fake = Missing({"1": (2024, article("1"))})
    summary = eutils_harvest.harvest(catalogue, tmp_path, catalogue.get(SOURCE), 2024, get=fake)
    assert summary.missing == 1 and not summary.complete
    assert any("not marked as read in full" in line for line in summary.lines())


def test_the_years_a_run_reads(catalogue: Registry) -> None:
    ds = catalogue.get(SOURCE)
    today = date(2026, 12, 25)
    assert eutils_harvest.years(ds, None, today=today) == [2025, 2026, 2027]
    assert eutils_harvest.years(ds, "all", today=today)[0] == ds.entry.source.config().first_year  # type: ignore[attr-defined]
    assert eutils_harvest.years(ds, "2001", today=today) == [2001]
    assert eutils_harvest.years(ds, "1800", today=today) == []
    with pytest.raises(eutils_harvest.HarvestRefused):
        eutils_harvest.years(ds, "soon")


def test_a_published_report_is_found_beside_the_conference_abstracts_and_said_to_be_one(
    catalogue: Registry, tmp_path: Path
) -> None:
    _harvest(catalogue, tmp_path, {"1": (2024, article("1", title="Endocarditis due to Bartonella."))})
    idweek = catalogue.get("idweek_abstracts")
    doi = "10.1093/ofid/ofad500.001"
    private.write_rows(
        tmp_path, idweek, "year=2024",
        [a_row(doi, year=2024, title="Bartonella endocarditis cluster")], complete=True,
    )  # fmt: skip
    out = tools.find_prior_work(
        catalogue, _engine(catalogue, tmp_path), condition="Bartonella endocarditis", fmt="json"
    )
    rows = _named(out)
    # The abstract holds the words as written, so it comes first; the report holds them apart.
    assert [(r["record_type"], r["pmid"]) for r in rows] == [
        ("meeting abstract", None),
        ("published case report", "1"),
    ]
    assert rows[1]["link"] == "https://pubmed.ncbi.nlm.nih.gov/1/"
    assert rows[1]["abstract_licence"] == "Synthetic notice."
    notes = " ".join(out["notes"])  # type: ignore[index]
    assert "1 listed here hold 'Bartonella endocarditis' as written; 1 more hold all of" in notes
    assert "Courtesy of the U.S. National Library of Medicine" in notes
    assert "PubMed case reports: 1 matching case report in 2024" in notes


def test_subject_headings_are_searched(catalogue: Registry, tmp_path: Path) -> None:
    _harvest(catalogue, tmp_path, {"1": (2024, article("1", title="A case.", abstract=[]))})
    out = tools.find_prior_work(
        catalogue,
        _engine(catalogue, tmp_path),
        condition="bacterial endocarditis",
        conference="PubMed",
        fmt="json",
    )
    assert [r["pmid"] for r in _named(out)] == ["1"]


def test_a_retracted_report_is_marked(catalogue: Registry, tmp_path: Path) -> None:
    _harvest(
        catalogue, tmp_path, {"1": (2024, article("1", types=["Case Reports", "Retracted Publication"]))}
    )
    out = tools.find_prior_work(catalogue, _engine(catalogue, tmp_path), conference="PubMed", fmt="json")
    assert any("retracted publication" in n for n in out["notes"])  # type: ignore[index]


def test_a_year_read_with_no_report_counts_as_searched(catalogue: Registry, tmp_path: Path) -> None:
    _harvest(catalogue, tmp_path, {"1": (2024, article("1"))})
    _harvest(catalogue, tmp_path, {}, 2023)
    out = tools.find_prior_work(
        catalogue,
        _engine(catalogue, tmp_path),
        conference="PubMed",
        years="2023",
        condition="Bartonella",
        fmt="json",
    )
    assert _named(out) == []
    assert any("0 matching case reports in 2023" in n for n in out["notes"])  # type: ignore[index]


def test_a_literature_question_is_handed_on_with_clinical_words_only(catalogue: Registry) -> None:
    out = tools.suggest_datasets(catalogue, QUESTION, fmt="json")
    notes = " ".join(out["notes"])  # type: ignore[index]
    assert "Run find_prior_work(condition='Bartonella endocarditis')" in notes
    assert "for 'Bartonella endocarditis AND Case Reports[pt]'" in notes
    assert "query_sql" not in notes
    got = {r["source_id"]: r for r in _named(out)}
    assert got[SOURCE]["can_answer"] == "unknown" and "heart" in got[SOURCE]["why"]


def test_a_reachable_store_with_nothing_in_it_is_not_called_unreachable(
    catalogue: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(private.HF_TOKEN_ENV, "synthetic")
    monkeypatch.setenv("HDR_PRIVATE_HF_OWNER", "synthetic-owner")
    monkeypatch.setattr(private, "_swap_in", lambda *args, **kwargs: None)
    _harvest(catalogue, tmp_path, {"1": (2024, article("1"))})
    out = tools.find_prior_work(catalogue, _engine(catalogue, tmp_path), condition="Bartonella", fmt="json")
    notes = " ".join(out["notes"])  # type: ignore[index]
    assert "nothing is stored for it yet" in notes and "could not be read now" not in notes
