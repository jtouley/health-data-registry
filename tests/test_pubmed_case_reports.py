"""PubMed case reports (ADR 0031): the E-utilities type, its harvest into the private store, and how find_prior_work
and suggest_datasets use it. Synthetic records only."""

from __future__ import annotations

import json
import re
import time
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import duckdb
import pytest
from pydantic import ValidationError

from health_data_registry import built_files, eutils_harvest, ingest, private, tools
from health_data_registry import registry as registry_module
from health_data_registry.adapters import eutils
from health_data_registry.fetch import FetchRefused
from health_data_registry.isolation import Isolation
from health_data_registry.landing import ingestion
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, RegistryError
from health_data_registry.source_config import EutilsConfig
from health_data_registry.store import RawFetch
from tests.private_store_helpers import a_row
from tests.pubmed_helpers import SOURCE, FakePubmed, article, article_set, fetched, search_answer

ERRATUM = "published case report; the journal has published a correction (erratum) to this paper"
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


def test_a_record_is_kept_as_pubmed_sends_it() -> None:
    [r] = eutils.parse_records(article_set(article("1")))
    assert r["article_title"] == "A synthetic <i>Bartonella</i> case."
    assert json.loads(r["abstract_parts"] or "") == [
        {"Label": "CASE", "text": "A synthetic patient."},
        {"text": "Plain part."},
    ]
    assert json.loads(r["author_list"] or "") == [
        {"LastName": "Doe", "ForeName": "Ann"},
        {"CollectiveName": "Synthetic Group"},
    ]
    # Nothing is made at load: no joined names, no plain title, no year.
    assert not {"title", "authors", "year", "doi"} & set(r)


def test_the_staging_step_makes_the_readable_columns(catalogue: Registry, tmp_path: Path) -> None:
    _harvest(catalogue, tmp_path, {"1": (2024, article("1", title="A <i>Bartonella</i> &amp; valve case."))})
    [held] = private.stored_rows(tmp_path, catalogue.get(SOURCE), "year=2024").values()
    assert held["article_title"] == "A <i>Bartonella</i> &amp; valve case." and "title" not in held
    got = _engine(catalogue, tmp_path).query_sql(f"SELECT * FROM {SOURCE}")
    [r] = [dict(zip(got["columns"], row, strict=True)) for row in got["rows"]]
    assert r["title"] == "A Bartonella & valve case."
    assert r["abstract_text"] == "CASE: A synthetic patient.\nPlain part."
    assert r["authors"] == "Ann Doe; Synthetic Group"
    assert (r["year"], r["published"], r["doi"]) == (2024, "2024 Jan", "10.5555/synthetic.1")
    assert r["mesh_headings"] == "Endocarditis, Bacterial / microbiology"
    assert r["corrections"] == "ErratumIn: Synth J. 2025"
    assert r["copyright_notice"] == "Synthetic notice." and r["retracted"] is False
    assert r["page_url"] == "https://pubmed.ncbi.nlm.nih.gov/1/"


def test_markup_in_a_name_or_a_superscript_is_neither_lost_nor_changes_a_number(
    catalogue: Registry, tmp_path: Path
) -> None:
    record = article("1", abstract=[(None, "Grew 10<sup>5</sup> CFU/mL of CO<sub>2</sub>-loving bacteria.")])
    record = record.replace("Synthetic Group", "<i>Bartonella</i> Study Group").replace(
        "<ForeName>Ann</ForeName>", "<ForeName>Ann</ForeName><Suffix>2<sup>nd</sup></Suffix>"
    )
    _harvest(catalogue, tmp_path, {"1": (2024, record)})
    got = _engine(catalogue, tmp_path).query_sql(f"SELECT authors, abstract_text FROM {SOURCE}")
    assert got["rows"] == [
        ["Ann Doe 2^nd; Bartonella Study Group", "Grew 10^5 CFU/mL of CO2-loving bacteria."]
    ]


def test_a_retracted_and_republished_notice_is_a_retraction(catalogue: Registry, tmp_path: Path) -> None:
    record = article("1").replace('RefType="ErratumIn"', 'RefType="RetractedandRepublishedIn"')
    _harvest(catalogue, tmp_path, {"1": (2024, record)})
    got = _engine(catalogue, tmp_path).query_sql(f"SELECT retracted FROM {SOURCE}")
    assert got["rows"] == [[True]]


def test_a_free_text_date_is_filed_by_its_first_year(catalogue: Registry) -> None:
    [a, b] = eutils.parse_records(
        article_set(article("1", medline_date="1998 Dec-1999 Jan"), article("2", year=None))
    )
    assert eutils.publication_year(a) == 1998
    assert eutils.publication_year(b) is None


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
        (ERRATUM, "1"),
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


@pytest.mark.parametrize(
    "record",
    [
        article("1", types=["Case Reports", "Retracted Publication"]),
        # The notice is linked before PubMed changes the publication type.
        article("1").replace('RefType="ErratumIn"', 'RefType="RetractionIn"'),
    ],
)
def test_a_retracted_report_is_never_shown_without_saying_so(
    catalogue: Registry, tmp_path: Path, record: str
) -> None:
    _harvest(catalogue, tmp_path, {"1": (2024, record)})
    engine = _engine(catalogue, tmp_path)
    out = tools.find_prior_work(catalogue, engine, conference="PubMed", fmt="json")
    assert [r["record_type"].split("; ")[0] for r in _named(out)] == ["RETRACTED published case report"]
    assert any("RETRACTED" in n for n in out["notes"])  # type: ignore[index]
    # A query that keeps only the title is told too.
    got = tools.query_sql(engine, f"SELECT title FROM {SOURCE}", fmt="json")
    assert any("RETRACTED in this result: PMID 1" in n for n in got["notes"])  # type: ignore[index]


def _failing(catalogue: Registry, row: dict[str, Any]) -> set[str]:
    """The contract's rules that one row, otherwise good, breaks."""
    good: dict[str, Any] = {
        "pmid": "1", "doi": "10.5555/a", "publication_types": "Case Reports", "corrections": None,
        "retracted": False, "year": 2024, "title": "T", "journal": "J", "authors": "A",
    }  # fmt: skip
    rows = [good, {**good, "pmid": "2", "doi": "10.5555/b", **row}]
    con = duckdb.connect()
    con.execute(
        "CREATE TABLE t (pmid VARCHAR, doi VARCHAR, publication_types VARCHAR, corrections VARCHAR, "
        "retracted BOOLEAN, year INTEGER, title VARCHAR, journal VARCHAR, authors VARCHAR, retrieved_at VARCHAR)"
    )
    for r in rows:
        con.execute("INSERT INTO t VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)", [r[k] for k in good])
    contract = catalogue.get(SOURCE).contract.raw
    broken = set()
    for rule in contract["schema"][0]["quality"]:
        found = con.execute(rule["query"].replace("{object}", "t")).fetchone()
        assert found is not None
        if found[0] != rule["mustBe"]:
            broken.add(rule["id"])
    return broken


@pytest.mark.parametrize(
    ("bad", "rule"),
    [
        ({"pmid": "1"}, "one_row_per_pmid"),
        ({"doi": "10.5555/A"}, "one_record_per_doi"),
        ({"publication_types": "Journal Article"}, "case_reports_only"),
        ({"publication_types": "Case Reports; Retracted Publication"}, "retraction_is_marked"),
        ({"corrections": "RetractionIn: Synth J."}, "retraction_is_marked"),
        ({"corrections": "RetractedandRepublishedIn: Synth J."}, "retraction_is_marked"),
        ({"year": None}, "year_is_plausible"),
        ({"title": None}, "title_filled"),
        ({"journal": None}, "journal_filled"),
    ],
)
def test_each_quality_rule_can_fail(catalogue: Registry, bad: dict[str, Any], rule: str) -> None:
    assert _failing(catalogue, {}) == set()
    assert _failing(catalogue, bad) == {rule}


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
    assert "for 'Bartonella AND endocarditis AND Case Reports[pt]'" in notes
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


def test_a_line_separator_inside_a_value_never_splits_a_stored_row(
    catalogue: Registry, tmp_path: Path
) -> None:
    """PubMed's text holds U+2028 and U+0085, which str.splitlines cuts at; a stored row is one line."""
    title = "A case\u2028of\u0085something."
    _harvest(catalogue, tmp_path, {"1": (2024, article("1", title=title))})
    _harvest(catalogue, tmp_path, {"2": (2023, article("2", year="2023"))}, 2023)
    [held] = private.stored_rows(tmp_path, catalogue.get(SOURCE), "year=2024").values()
    assert held["article_title"] == title
    out = tools.find_prior_work(catalogue, _engine(catalogue, tmp_path), conference="PubMed", fmt="json")
    assert sorted(r["pmid"] for r in _named(out)) == ["1", "2"]


def test_before_the_first_fill_the_answer_says_reports_are_not_loaded(
    catalogue: Registry, tmp_path: Path
) -> None:
    idweek = catalogue.get("idweek_abstracts")
    row = a_row("10.1093/ofid/ofad500.001", year=2024, title="Unrelated")
    private.write_rows(tmp_path, idweek, "year=2024", [row], complete=True)
    engine = _engine(catalogue, tmp_path)
    asked = {"condition": "Bartonella endocarditis", "fmt": "json"}
    out = tools.find_prior_work(catalogue, engine, **asked)  # type: ignore[arg-type]
    first = out["notes"][0]  # type: ignore[index]
    assert first.startswith("Published case reports aren't loaded here yet")
    assert "Search PubMed for 'Bartonella AND endocarditis AND Case Reports[pt]'" in first
    alone = tools.find_prior_work(catalogue, engine, conference="PubMed", **asked)  # type: ignore[arg-type]
    assert alone["message"].startswith("Published case reports aren't loaded here yet")  # type: ignore[index]
    assert "conference abstracts" not in alone["message"]  # type: ignore[index]


def test_a_partly_filled_store_says_so(catalogue: Registry, tmp_path: Path) -> None:
    _harvest(catalogue, tmp_path, {"1": (2024, article("1"))})
    out = tools.find_prior_work(catalogue, _engine(catalogue, tmp_path), conference="PubMed", fmt="json")
    first = out["notes"][0]  # type: ignore[index]
    assert first.startswith("1 matching case report found. More may exist: 1940-2023")


def test_a_long_run_of_hyphens_is_read_at_once_and_a_huge_condition_is_not_loosened() -> None:
    started = time.monotonic()
    assert tools._words_of("a" + "-" * 200_000) == []
    assert tools._words_of(" ".join(f"w{n}" for n in range(tools.MAX_LOOSE_WORDS + 1))) == []
    assert time.monotonic() - started < 2
    assert tools._words_of("non-typhoidal Salmonella aortitis") == ["non-typhoidal", "salmonella", "aortitis"]


@pytest.mark.parametrize(
    "warning",
    [
        {"warninglist": {"quotedphrasesnotfound": ['"Unknown Heading"[mh]'], "outputmessages": []}},
        {"errorlist": {"phrasesnotfound": ["nothing"], "fieldsnotfound": []}},
    ],
)
def test_a_search_term_pubmed_could_not_read_whole_is_refused(warning: dict[str, Any]) -> None:
    got = {"count": "0", "idlist": [], **warning}
    with pytest.raises(eutils.EutilsLayoutError):
        eutils.parse_search(json.dumps({"esearchresult": got}).encode())


def test_an_empty_year_is_not_a_warning() -> None:
    got = {"count": "0", "idlist": [], "warninglist": {"outputmessages": ["No items found."]}}
    assert eutils.parse_search(json.dumps({"esearchresult": got}).encode()) == (0, [])


def test_a_failed_write_never_loses_a_record_that_changed_year(
    catalogue: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ds = catalogue.get(SOURCE)
    _harvest(catalogue, tmp_path, {"1": (2024, article("1"))})

    def full(*args: Any, **kwargs: Any) -> int:
        raise OSError("disk full")

    monkeypatch.setattr(private, "write_rows", full)
    with pytest.raises(OSError, match="disk full"):
        _harvest(catalogue, tmp_path, {"1": (2025, article("1", year="2025"))}, 2025)
    assert list(private.stored_rows(tmp_path, ds, "year=2024")) == [("1",)]


def test_a_later_retraction_reaches_an_old_stored_year(catalogue: Registry, tmp_path: Path) -> None:
    _harvest(catalogue, tmp_path, {"1": (2001, article("1", year="2001"))}, 2001)
    retracted = article("1", year="2001", types=["Case Reports", "Retracted Publication"])

    class Sweep(FakePubmed):
        def __call__(self, url: str, *args: Any, **kwargs: Any) -> Any:
            if "esearch" in url:
                assert "hasretractionin" in url
                return fetched(url, search_answer(["1", "2"]))
            return super().__call__(url)

    lines = eutils_harvest.sweep_retractions(
        catalogue, tmp_path, catalogue.get(SOURCE), get=Sweep({"1": (2001, retracted)})
    )
    assert "2 records on PubMed with a retraction, concern or erratum, 1 of them held" in lines[0]
    got = _engine(catalogue, tmp_path).query_sql(f"SELECT retracted, search_year FROM {SOURCE}")
    assert got["rows"] == [[True, 2001]]
    assert private.is_complete(tmp_path, catalogue.get(SOURCE), "year=2001")


@pytest.mark.parametrize("term", ["  ", "(a[mh] OR b[mh]", "a[mh]) OR (b[mh]", '"a[mh]'])
def test_an_unfinished_search_term_is_refused(term: str) -> None:
    with pytest.raises(ValueError, match="term"):
        EutilsConfig(database="pubmed", term=term, first_year=2000)


def test_a_run_that_could_not_read_an_answer_does_not_replay_it(
    catalogue: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ds = catalogue.get(SOURCE)

    def bad(url: str, *args: Any, **kwargs: Any) -> Any:
        return fetched(url, b'{"esearchresult": {"ERROR": "Invalid db name"}}')

    config = ingestion(catalogue.root)
    assert config is not None
    job = ingest.Job(catalogue, tmp_path, ds, config.crawl, years="2024", get=bad)
    assert ingest.ingest(job, sleep=lambda s: None) == 1
    job.get = FakePubmed({"1": (2024, article("1"))})
    assert ingest.ingest(job, sleep=lambda s: None) == 0
    assert list(private.stored_rows(tmp_path, ds, "year=2024")) == [("1",)]


# PubMed's answer of 25 Dec 2026, its ERROR text as the harvest's log gave it.
_BUSY_ANSWER = json.dumps(
    {
        "esearchresult": {
            "ERROR": "Search Backend failed: XML Exception at /pubmed_gen/rbuild/version/20260413/entrez/2.20/"
            "src/internal/txxmldoc/XmlDocument.cpp(1449): code=6, XML: Parse failed"
        }
    }
).encode()


class _BusyFor(FakePubmed):
    """Says it is busy ``times`` times for the second year's search, then answers."""

    def __init__(self, times: int) -> None:
        super().__init__({"1": (2023, article("1", year="2023")), "2": (2024, article("2"))})
        self.times = times

    def __call__(self, url: str, *args: Any, **kwargs: Any) -> RawFetch:
        if "2024%5Bdp%5D" in url and self.times:
            self.times -= 1
            self.asked.append(url)
            return fetched(url, _BUSY_ANSWER)
        return super().__call__(url, *args, **kwargs)


@pytest.mark.parametrize(("times", "result"), [(2, 0), (99, 1)])
def test_a_busy_answer_is_tried_again_after_growing_waits(
    catalogue: Registry, tmp_path: Path, times: int, result: int
) -> None:
    config = ingestion(catalogue.root)
    assert config is not None
    fake, waits = _BusyFor(times), []
    job = ingest.Job(catalogue, tmp_path, catalogue.get(SOURCE), config.crawl, years="all", get=fake)
    assert ingest.ingest(job, sleep=waits.append) == result
    assert waits == list(config.crawl.retry_waits_s) == sorted(waits)
    # The years before the busy one are never asked for again, in this run or the next.
    assert sum("2023%5Bdp%5D" in u for u in fake.asked) == 1
    if result:  # the next run goes on from what was kept
        fake.times = 0
        assert ingest.ingest(job, sleep=waits.append) == 0
        assert sum("2023%5Bdp%5D" in u for u in fake.asked) == 1


def test_a_busy_fetch_is_busy_too_and_another_error_is_not() -> None:
    busy = ("Search Backend failed",)
    with pytest.raises(eutils.EutilsBusy):
        eutils.parse_records(b"<eEfetchResult><ERROR>Search Backend failed</ERROR></eEfetchResult>", busy)
    for body in (
        b"Search Backend failed: x",
        b'{"error": "Search Backend failed"}',
        b"<eEfetchResult><ERROR>Search Backend failed",
    ):
        with pytest.raises(eutils.EutilsBusy, match="Search Backend failed"):
            eutils.parse_records(body, busy)
    with pytest.raises(eutils.EutilsLayoutError) as other:
        eutils.parse_search(b'{"esearchresult": {"ERROR": "Invalid db name"}}', busy)
    assert not isinstance(other.value, eutils.EutilsBusy)


def test_the_crawl_workflow_takes_every_year_a_search_source_reads(catalogue: Registry) -> None:
    text = (catalogue.root / ".github/workflows/crawl-doi.yml").read_text(encoding="utf-8")
    pattern = re.search(r'"\$YEAR_IN" =~ (\S+) \]\]', text)
    assert pattern is not None
    first = catalogue.get(SOURCE).entry.source.config().first_year  # type: ignore[union-attr]
    for year in ("", "all", str(first), "1999", "2025"):
        assert re.fullmatch(pattern.group(1), year), year


def test_a_failed_request_after_a_busy_one_keeps_what_was_saved(catalogue: Registry, tmp_path: Path) -> None:
    class Down(_BusyFor):
        def __call__(self, url: str, *args: Any, **kwargs: Any) -> RawFetch:
            if "2024%5Bdp%5D" in url and not self.times:
                raise FetchRefused("unreachable", "PubMed did not answer")
            return super().__call__(url, *args, **kwargs)

    config = ingestion(catalogue.root)
    assert config is not None
    fake = Down(1)
    job = ingest.Job(catalogue, tmp_path, catalogue.get(SOURCE), config.crawl, years="all", get=fake)
    assert ingest.ingest(job, sleep=lambda s: None) == 1
    assert sum("2023%5Bdp%5D" in u for u in fake.asked) == 1


def test_older_saved_answers_never_replace_what_was_read_since(catalogue: Registry, tmp_path: Path) -> None:
    ds = catalogue.get(SOURCE)

    def read(records: dict[str, tuple[int, str]], hour: int) -> None:
        fake = FakePubmed(records)

        def at(url: str) -> RawFetch:
            return replace(fake(url), retrieved_at=datetime(2026, 12, 25, hour, tzinfo=UTC))

        eutils_harvest.harvest(catalogue, tmp_path, ds, 2024, get=at)

    newer = article("1", title="Corrected title", types=("Case Reports", "Retracted Publication"))
    read({"1": (2024, newer), "2": (2024, article("2"))}, hour=14)
    read({"1": (2024, article("1"))}, hour=9)  # saved before, replayed now
    held = private.stored_rows(tmp_path, ds, "year=2024")
    assert sorted(held) == [("1",), ("2",)]
    assert held[("1",)]["article_title"] == "Corrected title"
    read({"1": (2024, article("1"))}, hour=15)  # a later read still replaces the year
    assert list(private.stored_rows(tmp_path, ds, "year=2024")) == [("1",)]


def _at(records: dict[str, tuple[int, str]], hour: int) -> Any:
    """PubMed as it answered at ``hour``: what a run reads then, or replays later."""
    fake = FakePubmed(records)

    def get(url: str) -> RawFetch:
        query = parse_qs(urlsplit(url).query)
        if "hasretractionin" in query.get("term", [""])[0]:
            answer = fetched(url, search_answer(list(records)))
        else:
            answer = fake(url)
        return replace(answer, retrieved_at=datetime(2026, 12, 25, hour, tzinfo=UTC))

    return get


def test_a_replayed_year_never_takes_back_a_record_that_has_since_moved(
    catalogue: Registry, tmp_path: Path
) -> None:
    ds = catalogue.get(SOURCE)
    newer = article("1", year="2024", title="Moved and corrected")
    eutils_harvest.harvest(catalogue, tmp_path, ds, 2024, get=_at({"1": (2024, newer)}, hour=14))
    older = article("1", year="2023")
    eutils_harvest.harvest(catalogue, tmp_path, ds, 2023, get=_at({"1": (2023, older)}, hour=9))
    assert list(private.stored_rows(tmp_path, ds, "year=2023")) == []
    assert private.stored_rows(tmp_path, ds, "year=2024")[("1",)]["article_title"] == "Moved and corrected"


def test_a_replayed_retraction_sweep_never_replaces_a_newer_row(catalogue: Registry, tmp_path: Path) -> None:
    ds = catalogue.get(SOURCE)
    newer = article("1", title="Corrected title")
    eutils_harvest.harvest(catalogue, tmp_path, ds, 2024, get=_at({"1": (2024, newer)}, hour=14))
    eutils_harvest.sweep_retractions(catalogue, tmp_path, ds, get=_at({"1": (2024, article("1"))}, hour=9))
    assert private.stored_rows(tmp_path, ds, "year=2024")[("1",)]["article_title"] == "Corrected title"
    eutils_harvest.sweep_retractions(catalogue, tmp_path, ds, get=_at({"1": (2024, article("1"))}, hour=15))
    assert private.stored_rows(tmp_path, ds, "year=2024")[("1",)]["article_title"] != "Corrected title"


def test_a_year_before_the_source_starts_says_so(
    catalogue: Registry, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = ingestion(catalogue.root)
    assert config is not None
    job = ingest.Job(
        catalogue, tmp_path, catalogue.get(SOURCE), config.crawl, years="1925", get=FakePubmed({})
    )
    assert ingest.ingest(job, sleep=lambda s: None) == 0
    assert "nothing to read for 1925; this source starts in 1940" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("asked", "stored"),
    [
        ("Cutibacterium acnes endocarditis", "Propionibacterium acnes endocarditis"),
        ("Propionibacterium endocarditis", "Endocarditis from Cutibacterium"),
        ("TAVR endocarditis", "Endocarditis after TAVI"),
        ("Streptococcus gallolyticus endocarditis", "Streptococcus bovis endocarditis"),
        ("toxoplasmosis after heart transplant", "Toxoplasmosis: a case following cardiac transplantation"),
        ("kidney transplant aortitis", "Aortitis in a man with a renal transplant"),
        ("LVAD candidemia", "Candidemia with a ventricular assist device"),
        ("melioidosis mycotic aneurysm", "Infected aneurysm due to melioidosis"),
        ("pacemaker infection nontuberculous mycobacteria", "Pacemaker infection: atypical mycobacteria"),
        ("toxoplasmosis heart transplant", "Toxoplasmosis in a heart and kidney transplant recipient"),
        ("toxoplasmosis heart transplant", "Toxoplasmosis in a heart-transplant recipient"),
        ("mycotic aneurysm", "Mycotic abdominal aortic aneurysm due to Salmonella"),
        ("aortitis in kidney transplants", "Aortitis in a renal transplant"),
    ],
)
def test_a_renamed_organism_is_found_under_either_name(
    catalogue: Registry, tmp_path: Path, asked: str, stored: str
) -> None:
    _harvest(catalogue, tmp_path, {"1": (2024, article("1", title=stored))})
    out = tools.find_prior_work(catalogue, _engine(catalogue, tmp_path), condition=asked, fmt="json")
    assert len(_named(out)) == 1
    said = " ".join(out["notes"])  # type: ignore[index]
    assert "was also searched as" in said and "https://pubmed.ncbi.nlm.nih.gov/?term=" in said


def test_a_transplant_of_another_organ_is_not_a_heart_transplant(catalogue: Registry, tmp_path: Path) -> None:
    other = article("1", title="Chagas disease and heart failure in a renal transplant recipient")
    _harvest(catalogue, tmp_path, {"1": (2024, other)})
    out = tools.find_prior_work(
        catalogue, _engine(catalogue, tmp_path), condition="Chagas after heart transplant", fmt="json"
    )
    assert _named(out) == []


def test_a_right_heart_pump_is_not_searched_as_a_left_one() -> None:
    others = tools._renamed("right ventricular assist device infection")[0]
    assert others == ["RVAD infection"]


def test_a_third_renamed_name_is_said_to_be_searched_as_written() -> None:
    term = "LVAD Mycobacterium abscessus infection after heart transplant"
    notes = tools._match_notes([("condition", term)], {term: False}, [], counting=False)
    assert any("'heart transplant' was searched only as written" in n for n in notes)


def test_an_unrelated_condition_has_no_other_names(catalogue: Registry, tmp_path: Path) -> None:
    _harvest(catalogue, tmp_path, {"1": (2024, article("1"))})
    out = tools.find_prior_work(catalogue, _engine(catalogue, tmp_path), condition="Bartonella", fmt="json")
    assert "was also searched as" not in " ".join(out["notes"])  # type: ignore[index]


def test_an_abbreviated_species_is_never_split_into_its_letter(catalogue: Registry, tmp_path: Path) -> None:
    other = article(
        "1", title="Aneurysm from Mycobacterium bovis", abstract=((None, "The patient's aneurysm."),)
    )
    _harvest(catalogue, tmp_path, {"1": (2024, other)})
    for asked in ("Streptococcus gallolyticus aneurysm", "S. bovis aneurysm"):
        out = tools.find_prior_work(catalogue, _engine(catalogue, tmp_path), condition=asked, fmt="json")
        assert _named(out) == []


def test_the_note_and_the_pubmed_search_cover_every_name_and_filter(
    catalogue: Registry, tmp_path: Path
) -> None:
    records = {
        "1": (2024, article("1", title="Streptococcus bovis endocarditis")),
        "2": (2024, article("2", title="Endocarditis of the valve: Streptococcus bovis")),
    }
    _harvest(catalogue, tmp_path, records)
    out = tools.find_prior_work(
        catalogue, _engine(catalogue, tmp_path), condition="Streptococcus gallolyticus endocarditis",
        years="2024", fmt="json",
    )  # fmt: skip
    said = " ".join(out["notes"])  # type: ignore[index]
    assert "1 listed here hold 'Streptococcus gallolyticus endocarditis' or one of those names" in said
    assert "not exact synonyms" in said and "same organism" not in said
    link = re.search(r"https://pubmed\S+", said)
    assert link is not None
    term = parse_qs(urlsplit(link.group()).query)["term"][0]
    assert (
        "gallolyticus" in term
        and '"Streptococcus bovis"' in term
        and "AND endocarditis AND 2024:2024[dp]" in term
    )


def test_two_renamed_names_are_both_searched_and_a_name_is_never_split(
    catalogue: Registry, tmp_path: Path
) -> None:
    apart = article("2", title="Aortic repair", abstract=((None, "A transcatheter procedure on a valve."),))
    records = {
        "1": (2024, article("1", title="TAVI endocarditis due to Propionibacterium acnes")),
        "2": (2024, apart),
    }
    _harvest(catalogue, tmp_path, records)
    for asked in ("TAVR endocarditis due to Cutibacterium acnes", "TAVI"):
        out = tools.find_prior_work(catalogue, _engine(catalogue, tmp_path), condition=asked, fmt="json")
        assert len(_named(out)) == 1, asked


def test_a_year_read_before_the_selection_changed_is_read_in_part(
    catalogue: Registry, tmp_path: Path
) -> None:
    _harvest(catalogue, tmp_path, {"1": (2024, article("1"))})
    ds = catalogue.get(SOURCE)
    record = private.area(tmp_path, ds.id) / f"year=2024{private.MANIFEST_SUFFIX}"
    held = json.loads(record.read_text())
    assert held["search"] == private.search_digest(ds)
    engine = _engine(catalogue, tmp_path)
    engine.manifest(SOURCE)
    assert engine.private_partitions(SOURCE) == {"year=2024": True}
    record.write_text(json.dumps({**held, "search": "an-earlier-term"}))
    later = _engine(catalogue, tmp_path)
    later.manifest(SOURCE)
    assert later.private_partitions(SOURCE) == {"year=2024": False}


def _read_under_an_earlier_term(lake: Path) -> None:
    record = private.area(lake, SOURCE) / f"year=2024{private.MANIFEST_SUFFIX}"
    record.write_text(json.dumps({**json.loads(record.read_text()), "search": "an-earlier-term"}))


def test_a_search_of_a_year_read_before_the_widening_says_so_and_counts_no_zero(
    catalogue: Registry, tmp_path: Path
) -> None:
    _harvest(catalogue, tmp_path, {"1": (2024, article("1"))})
    _read_under_an_earlier_term(tmp_path)
    engine = _engine(catalogue, tmp_path)
    out = tools.find_prior_work(catalogue, engine, condition="toxoplasmosis", conference="PubMed", fmt="json")
    assert "read before this collection was widened" in json.dumps(out)
    said = json.dumps(
        tools.find_prior_work(
            catalogue, engine, condition="toxoplasmosis", conference="PubMed", count_by=["year"], fmt="json"
        )
    )
    assert "These counts are not complete" in said and "[2024, 0]" not in said


def test_a_hosted_search_reads_the_store_from_its_file_and_answers_the_same(
    catalogue: Registry, tmp_path: Path
) -> None:
    _harvest(catalogue, tmp_path, {"1": (2024, article("1")), "2": (2024, article("2", title="Q fever"))})
    plain = _engine(catalogue, tmp_path)
    hosted_engine = _engine(catalogue, tmp_path)
    hosted_engine.isolation = Isolation()
    assert SOURCE in hosted_engine.search_stores()
    hosted_engine.load_store(SOURCE)  # as the server does when it starts
    asked = [{"condition": "Bartonella"}, {"condition": "Q fever"}, {"count_by": ["year"]}]
    for question in asked:
        wanted = tools.find_prior_work(catalogue, plain, conference="PubMed", fmt="json", **question)
        got = tools.find_prior_work(catalogue, hosted_engine, conference="PubMed", fmt="json", **question)
        assert got == wanted
    (file,) = (tmp_path / "private" / ".built" / SOURCE).glob("*.parquet")
    assert file.stat().st_mode & 0o777 == 0o600
    assert [s.kind for s in hosted_engine._sources if s.dataset_id == SOURCE] == ["parquet"]
    file.unlink()  # gone from under the server: the store is read again, never answered from nothing
    again = tools.find_prior_work(
        catalogue, hosted_engine, conference="PubMed", fmt="json", condition="Q fever"
    )
    assert again == tools.find_prior_work(
        catalogue, plain, conference="PubMed", fmt="json", condition="Q fever"
    )


def test_a_store_whose_file_cannot_hold_its_types_stays_in_memory(
    catalogue: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _harvest(catalogue, tmp_path, {"1": (2024, article("1"))})
    reads = built_files.columns
    seen: list[str] = []

    def other_on_read_back(relation: Any) -> list[tuple[str, str]]:
        seen.append("read")
        return reads(relation) if len(seen) == 1 else []

    monkeypatch.setattr(built_files, "columns", other_on_read_back)
    engine = _engine(catalogue, tmp_path)
    engine.isolation = Isolation()
    engine.load_store(SOURCE)
    assert [s.kind for s in engine._sources if s.dataset_id == SOURCE] == ["table"]
    assert not list(private.built_folder(tmp_path, SOURCE).iterdir())


def test_the_search_stores_include_each_index_and_purge_removes_the_built_copy(
    catalogue: Registry, tmp_path: Path
) -> None:
    assert {"croi_abstracts_index", "croi_abstracts_text", SOURCE} <= set(
        _engine(catalogue, tmp_path).search_stores()
    )
    _harvest(catalogue, tmp_path, {"1": (2024, article("1"))})
    engine = _engine(catalogue, tmp_path)
    engine.isolation = Isolation()
    engine.load_store(SOURCE)
    assert list(private.built_folder(tmp_path, SOURCE).iterdir())
    private.purge(tmp_path, SOURCE, owner=None)
    assert not private.built_folder(tmp_path, SOURCE).exists()


def test_a_file_written_under_a_relative_folder_is_kept(
    catalogue: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    con = duckdb.connect(":memory:")
    con.execute(f'CREATE TABLE "{SOURCE}" (pmid VARCHAR)')
    path = built_files.write(con, Path("lake"), SOURCE)
    assert path.is_file()


@pytest.mark.parametrize(
    ("asked", "title", "found"),
    [
        ("fungal infection", "Candida parapsilosis endocarditis", True),
        ("fungal infection LVAD", "Aspergillus of a left ventricular assist device", True),
        ("fungal infection", "Cryptococcus aortitis", True),
        (
            "parasitic infection after kidney transplant",
            "Strongyloides in a renal transplant recipient",
            True,
        ),
        ("mycobacterial infection", "Mycobacterium abscessus graft infection", True),
        ("fungal infection", "Staphylococcus aureus endocarditis", False),
        ("mycobacterial infection", "Mycobacterial infections after transplant", True),
        ("mycobacterial infection", "Mycobacterial lung infection", True),
    ],
)
def test_a_general_word_also_finds_its_kinds(
    catalogue: Registry, tmp_path: Path, asked: str, title: str, found: bool
) -> None:
    _harvest(catalogue, tmp_path, {"1": (2024, article("1", title=title))})
    out = tools.find_prior_work(
        catalogue, _engine(catalogue, tmp_path), condition=asked, conference="PubMed", fmt="json"
    )
    assert bool(_named(out)) is found
    if found:
        assert "name only a kind of it" in json.dumps(out)


def test_a_general_word_is_named_only_where_it_was_expanded() -> None:
    assert not tools._general_notes("nontuberculous mycobacterial infection", False)
    assert not tools._general_notes("non-viral infection", False)
    assert tools._general_notes("fungal infection LVAD", False)
    words = tools._words_of("fungal infection LVAD")
    assert (
        "'fungal infection' (or a kind of it)"
        in tools._loose_note("fungal infection LVAD", words, False, [False], counting=False)[0]
    )


@pytest.mark.parametrize(
    ("asked", "years", "first"),
    [
        (
            "Bartonella",
            "2024",
            "1 matching case report found. More may exist: 2024 was read before this collection was widened.",
        ),
        ("Bartonella", None, "are not loaded yet; 2024 was read before this collection was widened."),
        ("toxoplasmosis", None, "This answer can't say whether any exist."),
    ],
)
def test_the_first_line_counts_the_matches_and_only_a_search_with_none_cannot_say(
    catalogue: Registry, tmp_path: Path, asked: str, years: str | None, first: str
) -> None:
    _harvest(catalogue, tmp_path, {"1": (2024, article("1"))})
    _read_under_an_earlier_term(tmp_path)
    out = tools.find_prior_work(
        catalogue, _engine(catalogue, tmp_path), condition=asked, years=years, conference="PubMed", fmt="json"
    )
    assert isinstance(out, dict) and first in out["notes"][0]
    assert ("can't say" in out["notes"][0]) is not bool(out["rows"])


def test_a_year_is_skipped_only_when_this_crawl_stored_it(
    catalogue: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ds = catalogue.get(SOURCE)
    records = {"11": (2024, article("11")), "12": (2024, article("12"))}
    _harvest(catalogue, tmp_path, records)

    def read(since: str) -> tuple[Any, FakePubmed]:
        fake = FakePubmed(records)
        return eutils_harvest.harvest(catalogue, tmp_path, ds, 2024, get=fake, since=since), fake

    summary, fake = read("2000-01-01T00:00:00+00:00")
    assert (summary.kept, summary.rows, fake.asked) == (True, 2, [])
    # Stored before this crawl began: read again.
    summary, fake = read("2999-01-01T00:00:00+00:00")
    assert not summary.kept and fake.asked
    # Stored since, but under an earlier term: read again.
    monkeypatch.setattr(private, "search_digest", lambda ds: "a-newer-term")
    summary, _ = read("2000-01-01T00:00:00+00:00")
    assert not summary.kept


def test_an_answer_links_a_record_by_its_own_page(catalogue: Registry, tmp_path: Path) -> None:
    _harvest(catalogue, tmp_path, {"11": (2024, article("11", title="Endocarditis due to Bartonella."))})
    out = tools.find_prior_work(catalogue, _engine(catalogue, tmp_path), condition="endocarditis", fmt="json")
    assert isinstance(out, dict)
    found = _named(out)
    row = found[0]
    assert row["link"] == "https://pubmed.ncbi.nlm.nih.gov/11/"
    assert row["metadata_url"] is None
    stored = private.stored_rows(tmp_path, catalogue.get(SOURCE), "year=2024")[("11",)]
    assert stored["source_url"] == row["link"]
    paired = tools.get_provenance(catalogue, _engine(catalogue, tmp_path), source_id=SOURCE, fmt="json")
    assert isinstance(paired, dict) and stored["request_url"] in {r[1] for r in paired["rows"]}


_MATH = 'xmlns:mml="http://www.w3.org/1998/Math/MathML"'


@pytest.mark.parametrize(
    ("written", "read"),
    [
        ("10<sup>5</sup> copies", "10^5 copies"),
        ("log<sub>10</sub> of H<sub>2</sub>O", "log10 of H2O"),
        (
            f"<mml:math {_MATH}><mml:msup><mml:mn>10</mml:mn><mml:mn>5</mml:mn></mml:msup></mml:math>/mL",
            "10^5/mL",
        ),
        (
            f"<mml:math {_MATH}><mml:msup><mml:mn>10</mml:mn><mml:mrow><mml:mo>-</mml:mo><mml:mn>3</mml:mn>"
            "</mml:mrow></mml:msup></mml:math>",
            "10^(-3)",
        ),
        (f"<mml:math {_MATH}><mml:msub><mml:mi>CD</mml:mi><mml:mn>4</mml:mn></mml:msub></mml:math>", "CD_4"),
        (
            f"<mml:math {_MATH}><mml:mfrac><mml:mn>1</mml:mn><mml:mn>2</mml:mn></mml:mfrac></mml:math> dose",
            "1/2 dose",
        ),
        (
            f"<mml:math {_MATH}><mml:msup><mml:msup><mml:mn>2</mml:mn><mml:mn>3</mml:mn></mml:msup><mml:mn>4</mml:mn>"
            "</mml:msup></mml:math>",
            "2^3 4 [formula: check it at the PubMed link]",
        ),
        (
            f"<mml:math {_MATH}><mml:mn>1</mml:mn><mml:mfrac><mml:mn>1</mml:mn><mml:mn>2</mml:mn></mml:mfrac></mml:math>",
            "1 1/2",
        ),
        (
            f"1<mml:math {_MATH}><mml:mfrac><mml:mn>1</mml:mn><mml:mn>2</mml:mn></mml:mfrac></mml:math>",
            "1 1/2",
        ),
        (f"<mml:math {_MATH}><mml:msqrt><mml:mn>2</mml:mn></mml:msqrt><mml:mn>5</mml:mn></mml:math>", "√2 5"),
        (
            f"<mml:math {_MATH}><mml:msup><mml:mn>10</mml:mn><mml:mn>2</mml:mn></mml:msup><mml:mn>3</mml:mn></mml:math>",
            "10^2 3",
        ),
        (
            f"<mml:math {_MATH}><mml:mn>5</mml:mn><mml:mphantom><mml:mn>0</mml:mn></mml:mphantom></mml:math>",
            "5",
        ),
        (
            f"<mml:math {_MATH}><mml:mi>f</mml:mi><mml:mfenced><mml:mn>1</mml:mn><mml:mn>5</mml:mn></mml:mfenced></mml:math>",
            "f 1 5 [formula: check it at the PubMed link]",
        ),
        (
            f'<mml:math {_MATH}><mml:mfrac linethickness="0"><mml:mi>n</mml:mi><mml:mi>k</mml:mi></mml:mfrac></mml:math>',
            "n k [formula: check it at the PubMed link]",
        ),
    ],
)
def test_a_power_or_fraction_is_never_run_into_one_number(
    catalogue: Registry, tmp_path: Path, written: str, read: str
) -> None:
    _harvest(catalogue, tmp_path, {"1": (2024, article("1", abstract=[(None, f"Endocarditis: {written}.")]))})
    out = tools.find_prior_work(
        catalogue, _engine(catalogue, tmp_path), condition="endocarditis", with_text=True, fmt="json"
    )
    assert _named(out)[0]["abstract_text"] == f"Endocarditis: {read}."


def test_the_original_title_and_the_other_abstract_are_kept_searched_and_said(
    catalogue: Registry, tmp_path: Path
) -> None:
    record = article(
        "1", title="[Not Available].", abstract=(), vernacular="Endocardite a Bartonella.",
        other_abstract="Un patient avec une valve synthetique.",
    )  # fmt: skip
    _harvest(catalogue, tmp_path, {"1": (2024, record)})
    out = tools.find_prior_work(
        catalogue, _engine(catalogue, tmp_path), condition="valve synthetique", with_text=True, fmt="json"
    )
    row = _named(out)[0]
    assert row["title"] == "Endocardite a Bartonella. [title in the article's own language]"
    assert row["abstract_text"].startswith("[Abstract supplied by the publisher, language: fre] Un patient")
    assert row["abstract_licence"] == "Other synthetic notice."


def test_a_concern_or_erratum_is_said_beside_the_record_type(catalogue: Registry, tmp_path: Path) -> None:
    record = article("1", title="Endocarditis.", notices=("ExpressionOfConcernIn", "RetractionIn"))
    _harvest(catalogue, tmp_path, {"1": (2024, record)})
    out = tools.find_prior_work(catalogue, _engine(catalogue, tmp_path), condition="endocarditis", fmt="json")
    said = _named(out)[0]["record_type"]
    assert said.startswith("RETRACTED published case report; ")
    assert "expression of concern" in said and "erratum" not in said


def test_an_unreadable_answer_drops_only_its_own_request(catalogue: Registry, tmp_path: Path) -> None:
    dropped: list[str] = []

    class Bad(FakePubmed):
        def __call__(self, url: str, *args: Any, **kwargs: Any) -> RawFetch:
            got = super().__call__(url)
            return fetched(url, b"<html>unknown</html>") if "efetch" in url else got

        def unanswered(self, url: str, why: str) -> None:
            dropped.append(url)

    summary = eutils_harvest.harvest(
        catalogue, tmp_path, catalogue.get(SOURCE), 2024, get=Bad({"1": (2024, article("1"))})
    )
    # Asked twice as a batch, then alone: each bad answer is dropped, no other, and the run goes on.
    assert (summary.refused, summary.complete) == (1, False)
    assert len(dropped) == 3 and all("efetch" in url for url in dropped)


def test_a_year_stored_in_an_earlier_shape_is_read_in_part_and_read_again(
    catalogue: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _harvest(catalogue, tmp_path, {"1": (2024, article("1"))})
    ds = catalogue.get(SOURCE)
    assert eutils_harvest.outdated_years(tmp_path, ds) == []
    monkeypatch.setattr(private, "RECORD_SHAPE", "a-later-shape")
    assert eutils_harvest.outdated_years(tmp_path, ds) == [2024]


class _Refusing(FakePubmed):
    """PubMed refusing, with status 400, any fetch that names one of ``bad``."""

    def __init__(self, records: dict[str, tuple[int, str]], bad: set[str]) -> None:
        super().__init__(records)
        self.bad = bad

    def __call__(self, url: str, *args: Any, **kwargs: Any) -> RawFetch:
        if "efetch" in url and self.bad & set(parse_qs(urlsplit(url).query)["id"][0].split(",")):
            self.asked.append(url)
            raise FetchRefused("http_error", "The publisher answered with status 400.", status=400)
        return super().__call__(url)


def test_a_refused_batch_is_read_one_record_at_a_time(catalogue: Registry, tmp_path: Path) -> None:
    ds = catalogue.get(SOURCE)
    records = {str(i): (2024, article(str(i))) for i in range(11, 15)}
    fake = _Refusing(records, {"12"})
    summary = eutils_harvest.harvest(catalogue, tmp_path, ds, 2024, get=fake)
    assert (summary.rows, summary.refused, summary.complete) == (3, 1, False)
    assert [len(parse_qs(urlsplit(u).query)["id"][0].split(",")) for u in fake.asked if "efetch" in u] == [
        4, 4, 1, 1, 1, 1,
    ]  # fmt: skip


def test_a_service_that_refuses_record_after_record_stops_the_year(
    catalogue: Registry, tmp_path: Path
) -> None:
    records = {str(i): (2024, article(str(i))) for i in range(11, 31)}
    fake = _Refusing(records, set(records))
    with pytest.raises(FetchRefused):
        eutils_harvest.harvest(catalogue, tmp_path, catalogue.get(SOURCE), 2024, get=fake)
    assert len([u for u in fake.asked if "efetch" in u]) == 7


def test_a_year_that_fails_leaves_the_others_read_newest_first(
    catalogue: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[int] = []

    def harvest(registry: Any, lake: Any, ds: Any, year: int, **kwargs: Any) -> Any:
        asked.append(year)
        if year == 2027:
            raise eutils.EutilsLayoutError("an invented fault")
        return eutils_harvest.HarvestSummary(source=ds.id, year=year)

    monkeypatch.setattr(eutils_harvest, "harvest", harvest)
    monkeypatch.setattr(eutils_harvest, "years", lambda ds, years: [2025, 2026, 2027])
    monkeypatch.setattr(eutils_harvest, "outdated_years", lambda lake, ds: [1999, 2001, 2026])
    monkeypatch.setattr(eutils_harvest, "sweep_retractions", lambda *args, **kwargs: ["swept"])
    ds = catalogue.get(SOURCE)
    config = ingestion(catalogue.root)
    assert config is not None
    job = ingest.Job(catalogue, tmp_path, ds, config.crawl, get=FakePubmed({}))
    run = ingest.READERS["harvest"](job, ingest.crawl_of(job, [ds], lambda: None))
    assert asked == [2027, 2026, 2025, 2001, 1999]
    assert not run.done and "2027" in str(run.failed)


def test_the_notice_sweep_writes_each_year_once(
    catalogue: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    records = {str(i): (2024, article(str(i))) for i in range(11, 15)}
    _harvest(catalogue, tmp_path, records)
    written: list[str] = []
    real = private.write_rows

    def write(lake: Any, ds: Any, partition: str, rows: Any, **kwargs: Any) -> int:
        written.append(partition)
        return real(lake, ds, partition, rows, **kwargs)

    monkeypatch.setattr(private, "write_rows", write)

    class Sweep(FakePubmed):
        def __call__(self, url: str, *args: Any, **kwargs: Any) -> RawFetch:
            if "esearch" in url:
                return fetched(url, search_answer(list(records)))
            return super().__call__(url)

    eutils_harvest.sweep_retractions(catalogue, tmp_path, catalogue.get(SOURCE), get=Sweep(records))
    assert written == ["year=2024"]


def test_a_text_column_named_in_part_or_an_empty_busy_phrase_is_refused(catalogue: Registry) -> None:
    entry = catalogue.get(SOURCE).entry
    assert entry.research_columns is not None
    partial_text = entry.research_columns.model_copy(update={"text_stored": ["abstract_parts"]})
    with pytest.raises(RegistryError, match="other_abstracts"):
        registry_module._text_is_readable_in_the_store(
            entry.model_copy(update={"research_columns": partial_text})
        )
    with pytest.raises(ValidationError):
        EutilsConfig(database="pubmed", term="x", first_year=1940, busy_phrases=[""])


def _many_batches(catalogue: Registry, lake: Path, rows: int, batches: int) -> None:
    """``rows`` stored records read by ``batches`` requests, each address as long as one for 200 ids."""
    ds = catalogue.get(SOURCE)
    _harvest(catalogue, lake, {"1": (2024, article("1", title="Endocarditis."))})
    [held] = private.stored_rows(lake, ds, "year=2024").values()
    made = [
        held
        | {
            "pmid": str(1000 + i),
            "article_ids": json.dumps([{"IdType": "doi", "value": f"10.5555/synthetic.{1000 + i}"}]),
            "request_url": f"https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi?id={'9' * 1800}&b={i % batches}",
            "raw_sha256": f"{i % batches:064x}",
        }
        for i in range(rows)
    ]
    private.write_rows(lake, ds, "year=2024", made, complete=True, replace=True)


@pytest.mark.parametrize("batches", [200, 1])
def test_pages_fill_and_no_row_carries_its_request_address(
    catalogue: Registry, tmp_path: Path, batches: int
) -> None:
    _many_batches(catalogue, tmp_path, 300, batches)
    engine = _engine(catalogue, tmp_path)
    first = tools.find_prior_work(catalogue, engine, condition="endocarditis", fmt="json")
    assert isinstance(first, dict)
    assert first["page"]["pages"] < 15 and len(first["rows"]) > 20
    assert "efetch.fcgi" not in json.dumps(first)
    said = [n for n in first["notes"] if "get_provenance gives the address" in n]
    assert len(said) == 1
    text = tools.find_prior_work(catalogue, _engine(catalogue, tmp_path), condition="endocarditis")
    assert "get_provenance gives the address" in str(text) and "efetch.fcgi" not in str(text)
    row = _named(first)[0]
    assert row["link"].startswith("https://pubmed.ncbi.nlm.nih.gov/") and row["metadata_sha256"]
    assert row["metadata_url"] is None and row["retrieved_at"]


def test_get_provenance_pairs_each_hash_with_its_address_a_page_at_a_time(
    catalogue: Registry, tmp_path: Path
) -> None:
    _many_batches(catalogue, tmp_path, 300, 300)
    engine = _engine(catalogue, tmp_path)
    out = tools.get_provenance(catalogue, engine, source_id=SOURCE, fmt="json")
    assert isinstance(out, dict) and out["page"]["pages"] > 1
    pairs: dict[str, str] = {}
    while True:
        assert len(json.dumps(out)) < 80_000  # one page, never the whole list at once
        at = {name: i for i, name in enumerate(out["columns"])}
        pairs |= {r[at["audit_content_sha256"]]: r[at["url"]] for r in out["rows"]}
        if out["page"]["page"] == out["page"]["pages"]:
            break
        out = tools.get_provenance(
            catalogue, engine, source_id=SOURCE, fmt="json",
            page=out["page"]["page"] + 1, pin=out["page"]["pin"],
        )  # fmt: skip
    assert len(pairs) == 300
    assert all(url.endswith(f"&b={int(sha, 16)}") for sha, url in pairs.items())
