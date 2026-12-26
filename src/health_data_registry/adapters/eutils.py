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

Every value is as PubMed sends it, inline markup included; the ``pubmed_record`` staging step makes the plain text,
names and dates. The raw XML is kept, hash-addressed, beside the rows.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from datetime import date, timedelta
from typing import Any
from urllib.parse import urlencode
from xml.sax.saxutils import escape

from defusedxml import ElementTree as SafeET

from health_data_registry.adapters import LayoutError

# A record's creation date is never before this, nor after that: the bounds a split search starts from.
# Every record with a notice a reader must see: retracted (the publication type, or a linked retraction notice), an
# expression of concern or an erratum (PubMed's filters).
NOTICE_TERM = '("Retracted Publication"[pt] OR hasretractionin OR hasexpressionofconcernin OR haserratumin)'
# The elements of a record the harvest keeps (_record). Raise it when one is added: a year stored under an earlier
# shape counts as read in part, and the next run reads it again.
RECORD_SHAPE = "2"
_CREATED_FROM, _CREATED_UNTIL = date(1900, 1, 1), date(3000, 1, 1)


class EutilsLayoutError(LayoutError):
    """E-utilities answered in a shape this adapter doesn't read; nothing from that answer is kept."""

    def __init__(self, what: str) -> None:
        super().__init__(
            f"PubMed's service answered in a shape the harvester doesn't read ({what}), so nothing from that "
            "answer was kept."
        )


class EutilsBusy(EutilsLayoutError):
    """PubMed's service said it couldn't answer just now; the same request is worth sending again."""

    def __init__(self, said: str) -> None:
        LayoutError.__init__(
            self,
            f"PubMed's search service said it could not answer just now ({said}), so nothing from that answer "
            "was kept.",
        )


def _unread(what: str, answer: bytes, busy: Sequence[str]) -> EutilsLayoutError:
    """The refusal of an answer that isn't a good one: busy when it holds one of the phrases the catalog entry names
    as PubMed saying it is down (a passing fault, not one in the term), in whatever shape it says so."""
    for phrase in busy:
        if (at := answer.find(phrase.encode())) >= 0:
            return EutilsBusy(answer[at : at + 200].decode(errors="replace"))
    return EutilsLayoutError(what)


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


# The one warning a good search gives: a year with no record.
_NOTHING_FOUND = "No items found."


def parse_search(content: bytes, busy: Sequence[str] = ()) -> tuple[int, list[str]]:
    """(how many records the term selects, the ids returned). ESearch answers a heading it doesn't know with a
    warning and a smaller count, not an error, so any warning or error but "No items found." is refused: a renamed
    heading never empties a stored year."""
    try:
        got = json.loads(content)["esearchresult"]
        if "ERROR" in got:
            raise _unread(f"an error: {str(got['ERROR'])[:200]}", content, busy)
        if problems := _problems(got):
            raise _unread(f"a warning about the search term: {problems[:200]}", content, busy)
        return int(got["count"]), [str(i) for i in got["idlist"]]
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        if isinstance(e, EutilsLayoutError):
            raise
        raise _unread("no search result", content, busy) from e


def _problems(got: Mapping[str, Any]) -> str:
    """What ESearch says it couldn't use in the term, joined; empty for a term it read whole."""
    said = [
        str(value)
        for part in ("errorlist", "warninglist")
        for values in (got.get(part) or {}).values()
        for value in values
    ]
    return "; ".join(v for v in said if v != _NOTHING_FOUND)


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
    """An element's text as sent; None for an absent or empty one."""
    return element.text or None if element is not None else None


def _inner(element: Any) -> str | None:
    """What an element holds as sent, inline markup (``<i>``, ``<sup>``) included; None for nothing."""
    if element is None:
        return None
    inside = escape(element.text or "") + "".join(SafeET.tostring(c, encoding="unicode") for c in element)
    return inside or None


def _fields(element: Any, names: Sequence[str]) -> dict[str, str]:
    """The named children an element has, each as sent, inline markup included."""
    return {n: v for n in names if (v := _inner(element.find(n))) is not None}


def _listed(values: Sequence[Any]) -> str | None:
    """A repeated element's values as one JSON array, in the order sent; None when there is none."""
    return json.dumps(list(values), ensure_ascii=False) if values else None


def _abstract_part(part: Any) -> dict[str, str]:
    held = {k: v for k in ("Label", "NlmCategory") if (v := part.get(k)) is not None}
    return {**held, "text": _inner(part) or ""}


def _other_abstract(element: Any) -> dict[str, Any]:
    held: dict[str, Any] = {k: v for k in ("Type", "Language") if (v := element.get(k)) is not None}
    held["parts"] = [_abstract_part(a) for a in element.findall("AbstractText")]
    return {**held, **_fields(element, ("CopyrightInformation",))}


def _typed_ids(elements: Sequence[Any], attribute: str) -> list[dict[str, str | None]]:
    return [{attribute: e.get(attribute), "value": _text(e)} for e in elements]


def _heading(element: Any) -> dict[str, Any]:
    return {
        "DescriptorName": _text(element.find("DescriptorName")),
        "QualifierName": [_text(q) for q in element.findall("QualifierName")],
    }


def _correction(element: Any) -> dict[str, str]:
    held = {"RefType": element.get("RefType") or ""}
    return {**held, **_fields(element, ("RefSource", "PMID"))}


_PUB_DATE = ("Year", "Season", "Month", "Day", "MedlineDate")
_AUTHOR = ("LastName", "ForeName", "Initials", "Suffix", "CollectiveName")


def _record(node: Any) -> dict[str, str | None]:
    """One PubmedArticle as its own elements, keyed by the raw columns of the contract: every value as sent, a
    repeated or nested element as JSON. Nothing is joined, trimmed or worked out here (hard rule 15): the
    ``pubmed_record`` staging step does that."""
    citation = node.find("MedlineCitation")
    article = citation.find("Article") if citation is not None else None
    pmid = _text(citation.find("PMID")) if citation is not None else None
    if citation is None or article is None or not pmid or not pmid.isdigit():
        raise EutilsLayoutError("a record with no id or no article")
    pub_date = article.find("Journal/JournalIssue/PubDate")
    return {
        "pmid": pmid,
        "record_status": citation.get("Status"),
        "article_title": _inner(article.find("ArticleTitle")),
        "abstract_parts": _listed([_abstract_part(a) for a in article.findall("Abstract/AbstractText")]),
        "vernacular_title": _inner(article.find("VernacularTitle")),
        "other_abstracts": _listed([_other_abstract(o) for o in citation.findall("OtherAbstract")]),
        "copyright_information": _inner(article.find("Abstract/CopyrightInformation")),
        "author_list": _listed([_fields(a, _AUTHOR) for a in article.findall("AuthorList/Author")]),
        "journal_title": _text(article.find("Journal/Title")),
        "volume": _text(article.find("Journal/JournalIssue/Volume")),
        "issue": _text(article.find("Journal/JournalIssue/Issue")),
        "medline_pgn": _text(article.find("Pagination/MedlinePgn")),
        "pub_date": json.dumps(_fields(pub_date, _PUB_DATE)) if pub_date is not None else None,
        # The article's own ids, never a reference's.
        "article_ids": _listed(_typed_ids(node.findall("PubmedData/ArticleIdList/ArticleId"), "IdType")),
        "elocation_ids": _listed(_typed_ids(article.findall("ELocationID"), "EIdType")),
        "language_list": _listed([_text(e) for e in article.findall("Language")]),
        "publication_type_list": _listed(
            [_text(e) for e in article.findall("PublicationTypeList/PublicationType")]
        ),
        "mesh_heading_list": _listed([_heading(e) for e in citation.findall("MeshHeadingList/MeshHeading")]),
        "keyword_list": _listed([_inner(e) for e in citation.findall("KeywordList/Keyword")]),
        "comments_corrections_list": _listed(
            [_correction(c) for c in citation.findall("CommentsCorrectionsList/CommentsCorrections")]
        ),
    }


def publication_year(record: Mapping[str, str | None]) -> int | None:
    """The year of the journal issue, used only to file a record in one year's partition."""
    held = json.loads(record["pub_date"] or "{}")
    found = re.search(r"\b(1[7-9]\d\d|20\d\d)\b", held.get("MedlineDate") or held.get("Year") or "")
    return int(found.group(1)) if found else None


def parse_records(content: bytes, busy: Sequence[str] = ()) -> list[dict[str, str | None]]:
    """Every article of an EFetch answer. A book chapter (PubmedBookArticle) has another shape and isn't read."""
    try:
        root = SafeET.fromstring(content)
    except Exception as e:  # defusedxml's and expat's errors, whatever their class: a refusal
        raise _unread("not readable XML", content, busy) from e
    if root.tag != "PubmedArticleSet":
        raise _unread(f"a {root.tag} document", content, busy)
    return [_record(node) for node in root.findall("PubmedArticle")]
