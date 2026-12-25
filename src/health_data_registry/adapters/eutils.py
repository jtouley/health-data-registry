"""PubMed records by search term, through NCBI's E-utilities (ADR 0031).

PubMed is the National Library of Medicine's own index, so it is the primary source for a paper's record: its title,
authors, journal, abstract, publication types and subject headings, as the publisher sent them to NLM.

- ESearch (``esearch.fcgi``) gives the ids a term selects. For PubMed it returns at most the first 9,999
  (its own error message, read 25 Dec 2026), so a larger selection is split on the date each record was created
  (``[crdt]``), which every record has exactly once: the parts never overlap and none is missed.
- EFetch (``efetch.fcgi``, ``retmode=xml``) gives the records. Its XML is parsed by defusedxml, with entities and
  external references refused.

NLM's E-utilities guidance (nlm.nih.gov/dataguide/eutilities/utilities.html, read 25 Dec 2026): no more than three
requests a second; large jobs at weekends or between 9 PM and 5 AM Eastern. ``tool`` and ``email`` are optional and
never sent: a request carries only the catalog's search term, never a person's address or a question.

Every value is as PubMed gives it. Markup inside a title or an abstract (``<i>``, ``<sup>``) is removed, keeping its
text; a structured abstract keeps each part's label. The raw XML is kept, hash-addressed, beside the rows.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any
from urllib.parse import urlencode

from defusedxml import ElementTree as SafeET

from health_data_registry.adapters import LayoutError

PAGE_URL = "https://pubmed.ncbi.nlm.nih.gov/{pmid}/"
# A record's creation date is never before this, nor after that: the bounds a split search starts from.
_CREATED_FROM, _CREATED_UNTIL = date(1900, 1, 1), date(3000, 1, 1)
_SPACE = re.compile(r"\s+")


class EutilsLayoutError(LayoutError):
    """E-utilities answered in a shape this adapter doesn't read; nothing from that answer is kept."""

    def __init__(self, what: str) -> None:
        super().__init__(
            f"PubMed's service answered in a shape the harvester doesn't read ({what}), so nothing from that "
            "answer was kept."
        )


def year_term(term: str, year: int) -> str:
    """The search for one publication year of the catalog's term."""
    return f"({term}) AND {year}[dp]"


def created_term(term: str, first: date, last: date) -> str:
    return f'({term}) AND ("{first:%Y/%m/%d}"[crdt] : "{last:%Y/%m/%d}"[crdt])'


def search_url(base: str, database: str, term: str, limit: int) -> str:
    return f"{base}/esearch.fcgi?" + urlencode(
        {"db": database, "term": term, "retmax": limit, "retmode": "json"}
    )


def fetch_url(base: str, database: str, ids: Sequence[str]) -> str:
    return f"{base}/efetch.fcgi?" + urlencode(
        {"db": database, "id": ",".join(ids), "retmode": "xml"}, safe=","
    )


def parse_search(content: bytes) -> tuple[int, list[str]]:
    """(how many records the term selects, the ids returned)."""
    try:
        got = json.loads(content)["esearchresult"]
        if "ERROR" in got:
            raise EutilsLayoutError(f"an error: {str(got['ERROR'])[:200]}")
        return int(got["count"]), [str(i) for i in got["idlist"]]
    except (ValueError, KeyError, TypeError) as e:
        if isinstance(e, EutilsLayoutError):
            raise
        raise EutilsLayoutError("no search result") from e


def all_ids(search: Callable[[str, int], tuple[int, list[str]]], term: str, limit: int) -> list[str]:
    """Every id ``term`` selects. ``search(term, limit)`` is one ESearch. A selection larger than ``limit`` is
    halved on the creation date until each part fits; a part that can't be read whole stops the harvest."""
    total, ids = search(term, limit)
    if total <= limit:
        if len(ids) != total:
            raise EutilsLayoutError(f"{total} records counted, {len(ids)} ids given")
        return ids

    def split(first: date, last: date) -> list[str]:
        count, found = search(created_term(term, first, last), limit)
        if count <= limit:
            if len(found) != count:
                raise EutilsLayoutError(f"{count} records counted, {len(found)} ids given")
            return found
        if first == last:
            raise EutilsLayoutError(f"more than {limit} records created on {first}, which can't be split")
        middle = first + timedelta(days=(last - first).days // 2)
        return split(first, middle) + split(middle + timedelta(days=1), last)

    out = list(dict.fromkeys(split(_CREATED_FROM, _CREATED_UNTIL)))
    if len(out) < total:
        raise EutilsLayoutError(f"{total} records counted, but only {len(out)} read in parts")
    return out


def _text(element: Any) -> str | None:
    """An element's text with inline markup removed and runs of space collapsed; None for nothing."""
    if element is None:
        return None
    return _SPACE.sub(" ", "".join(element.itertext())).strip() or None


def _joined(values: Sequence[str | None], sep: str = "; ") -> str | None:
    return sep.join(v for v in values if v) or None


def _author(element: Any) -> str | None:
    group = _text(element.find("CollectiveName"))
    if group:
        return group
    first = _text(element.find("ForeName")) or _text(element.find("Initials"))
    return _joined([first, _text(element.find("LastName")), _text(element.find("Suffix"))], " ")


def _abstract(article: Any) -> str | None:
    parts = []
    for part in article.findall("Abstract/AbstractText"):
        body = _text(part)
        if body:
            label = part.get("Label")
            parts.append(f"{label}: {body}" if label else body)
    return "\n".join(parts) or None


def _heading(element: Any) -> str | None:
    name = _text(element.find("DescriptorName"))
    if not name:
        return None
    qualifiers = _joined([_text(q) for q in element.findall("QualifierName")], ", ")
    return f"{name} / {qualifiers}" if qualifiers else name


def _published(date_element: Any) -> str | None:
    """The journal issue's publication date as PubMed gives it: Year Month Day, or its free MedlineDate."""
    if date_element is None:
        return None
    return _text(date_element.find("MedlineDate")) or _joined(
        [_text(date_element.find(t)) for t in ("Year", "Season", "Month", "Day")], " "
    )


@dataclass(frozen=True)
class Record:
    pmid: str
    # The year of the journal issue's publication date; None when the date names none.
    year: int | None
    title: str | None
    authors: str | None
    journal: str | None
    volume: str | None
    issue: str | None
    pages: str | None
    published: str | None
    doi: str | None
    pmcid: str | None
    language: str | None
    publication_types: str | None
    mesh_headings: str | None
    keywords: str | None
    corrections: str | None
    record_status: str | None
    abstract_text: str | None
    copyright_notice: str | None


def _record(node: Any) -> Record:
    citation = node.find("MedlineCitation")
    article = citation.find("Article") if citation is not None else None
    pmid = _text(citation.find("PMID")) if citation is not None else None
    if citation is None or article is None or not pmid or not pmid.isdigit():
        raise EutilsLayoutError("a record with no id or no article")
    issue = article.find("Journal/JournalIssue")
    published = _published(issue.find("PubDate") if issue is not None else None)
    year = re.search(r"\b(1[7-9]\d\d|20\d\d)\b", published or "")
    ids = {
        i.get("IdType"): _text(i) for i in node.findall("PubmedData/ArticleIdList/ArticleId")
    }  # the article's own ids, never a reference's
    doi = ids.get("doi") or _joined(
        [_text(e) for e in article.findall("ELocationID") if e.get("EIdType") == "doi"][:1]
    )
    return Record(
        pmid=pmid,
        year=int(year.group(1)) if year else None,
        title=_text(article.find("ArticleTitle")),
        authors=_joined([_author(a) for a in article.findall("AuthorList/Author")]),
        journal=_text(article.find("Journal/Title")),
        volume=_text(issue.find("Volume")) if issue is not None else None,
        issue=_text(issue.find("Issue")) if issue is not None else None,
        pages=_text(article.find("Pagination/MedlinePgn")),
        published=published,
        doi=doi,
        pmcid=ids.get("pmc"),
        language=_joined([_text(e) for e in article.findall("Language")]),
        publication_types=_joined([_text(e) for e in article.findall("PublicationTypeList/PublicationType")]),
        mesh_headings=_joined([_heading(e) for e in citation.findall("MeshHeadingList/MeshHeading")]),
        keywords=_joined([_text(e) for e in citation.findall("KeywordList/Keyword")]),
        corrections=_joined(
            [
                _joined([c.get("RefType"), _text(c.find("RefSource"))], ": ")
                for c in citation.findall("CommentsCorrectionsList/CommentsCorrections")
                if c.get("RefType") != "Cites"
            ]
        ),
        record_status=citation.get("Status"),
        abstract_text=_abstract(article),
        copyright_notice=_text(article.find("Abstract/CopyrightInformation")),
    )


def parse_records(content: bytes) -> list[Record]:
    """Every article of an EFetch answer. A book chapter (PubmedBookArticle) has another shape and isn't read."""
    try:
        root = SafeET.fromstring(content)
    except Exception as e:  # defusedxml's and expat's errors, whatever their class: a refusal
        raise EutilsLayoutError("not readable XML") from e
    if root.tag != "PubmedArticleSet":
        raise EutilsLayoutError(f"a {root.tag} document")
    return [_record(node) for node in root.findall("PubmedArticle")]
