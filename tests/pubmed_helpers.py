"""Synthetic E-utilities answers and stored rows for the PubMed tests. No record here is a real one."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs, urlsplit

from health_data_registry.store import RawFetch

SOURCE = "pubmed_case_reports"


def article(
    pmid: str,
    *,
    year: str | None = "2024",
    title: str = "A synthetic <i>Bartonella</i> case.",
    abstract: Sequence[tuple[str | None, str]] = (("CASE", "A synthetic patient."), (None, "Plain part.")),
    medline_date: str | None = None,
    types: Sequence[str] = ("Case Reports", "Journal Article"),
    vernacular: str | None = None,
    other_abstract: str | None = None,
    notices: Sequence[str] = ("ErratumIn",),
) -> str:
    parts = "".join(
        f"<AbstractText{f' Label={chr(34)}{label}{chr(34)}' if label else ''}>{text}</AbstractText>"
        for label, text in abstract
    )
    date = f"<MedlineDate>{medline_date}</MedlineDate>" if medline_date else ""
    if year and not medline_date:
        date = f"<Year>{year}</Year><Month>Jan</Month>"
    kinds = "".join(f"<PublicationType>{t}</PublicationType>" for t in types)
    native = f"<VernacularTitle>{vernacular}</VernacularTitle>" if vernacular else ""
    other = (
        f'<OtherAbstract Type="Publisher" Language="fre"><AbstractText>{other_abstract}</AbstractText>'
        "<CopyrightInformation>Other synthetic notice.</CopyrightInformation></OtherAbstract>"
        if other_abstract
        else ""
    )
    linked = "".join(
        f'<CommentsCorrections RefType="{n}"><RefSource>Synth J. 2025</RefSource></CommentsCorrections>'
        for n in notices
    )
    abstracted = (
        f"<Abstract>{parts}<CopyrightInformation>Synthetic notice.</CopyrightInformation></Abstract>"
        if parts
        else ""
    )
    return f"""<PubmedArticle><MedlineCitation Status="MEDLINE"><PMID Version="1">{pmid}</PMID>
<Article><Journal><JournalIssue><Volume>7</Volume><Issue>2</Issue><PubDate>{date}</PubDate></JournalIssue>
<Title>Synthetic Journal</Title></Journal><ArticleTitle>{title}</ArticleTitle>
<Pagination><MedlinePgn>e1-e2</MedlinePgn></Pagination>
{abstracted}{native}
<AuthorList><Author><LastName>Doe</LastName><ForeName>Ann</ForeName></Author>
<Author><CollectiveName>Synthetic Group</CollectiveName></Author></AuthorList>
<Language>eng</Language><PublicationTypeList>{kinds}</PublicationTypeList></Article>
<MeshHeadingList><MeshHeading><DescriptorName>Endocarditis, Bacterial</DescriptorName>
<QualifierName>microbiology</QualifierName></MeshHeading></MeshHeadingList>
<CommentsCorrectionsList><CommentsCorrections RefType="Cites"><RefSource>Ignored</RefSource></CommentsCorrections>
{linked}
</CommentsCorrectionsList>{other}</MedlineCitation>
<PubmedData><ArticleIdList><ArticleId IdType="pubmed">{pmid}</ArticleId>
<ArticleId IdType="doi">10.5555/synthetic.{pmid}</ArticleId></ArticleIdList>
<ReferenceList><Reference><ArticleIdList><ArticleId IdType="doi">10.5555/a.reference</ArticleId></ArticleIdList>
</Reference></ReferenceList></PubmedData></PubmedArticle>"""


def article_set(*articles: str) -> bytes:
    head = '<?xml version="1.0" ?><!DOCTYPE PubmedArticleSet PUBLIC "-//NLM//DTD" "https://dtd.nlm.nih.gov/x.dtd">'
    return f"{head}<PubmedArticleSet>{''.join(articles)}</PubmedArticleSet>".encode()


def search_answer(ids: Sequence[str], count: int | None = None) -> bytes:
    got = {"count": str(len(ids) if count is None else count), "idlist": list(ids)}
    return json.dumps({"esearchresult": got}).encode()


def fetched(url: str, content: bytes) -> RawFetch:
    return RawFetch(
        url=url,
        content=content,
        sha256=hashlib.sha256(content).hexdigest(),
        retrieved_at=datetime(2026, 12, 25, 12, 0, tzinfo=UTC),
    )


class FakePubmed:
    """Answers ESearch and EFetch from ``records`` (pmid -> (year, article XML)). Keeps the URLs asked."""

    def __init__(self, records: dict[str, tuple[int, str]]) -> None:
        self.records, self.asked = records, []  # type: ignore[var-annotated]

    def __call__(self, url: str, *args: Any, **kwargs: Any) -> RawFetch:
        self.asked.append(url)
        query = parse_qs(urlsplit(url).query)
        if urlsplit(url).path.endswith("esearch.fcgi"):
            year = int(re.search(r"(\d{4})\[dp\]", query["term"][0]).group(1))  # type: ignore[union-attr]
            return fetched(url, search_answer([p for p, (y, _) in self.records.items() if y == year]))
        ids = query["id"][0].split(",")
        return fetched(url, article_set(*(self.records[i][1] for i in ids if i in self.records)))
