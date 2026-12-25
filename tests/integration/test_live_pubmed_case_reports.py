"""Live route check for PubMed (ADR 0031): the catalog's term still selects records, ESearch and EFetch answer in the
shapes the adapter reads, and no id or record parameter names a person. Fetches at test time through the harvester's
own polite getter and writes nothing."""

from __future__ import annotations

import pytest

from health_data_registry import eutils_harvest
from health_data_registry.adapters import eutils
from health_data_registry.crawl import Robots, fetcher
from health_data_registry.registry import load_registry

pytestmark = pytest.mark.network

SOURCE = "pubmed_case_reports"


def test_pubmed_answers_as_the_catalog_reads_it() -> None:
    reg = load_registry()
    ds = reg.get(SOURCE)
    cfg = eutils_harvest.config(ds)
    host = ds.entry.source.host
    hosts = ds.entry.source.hosts
    get = fetcher(reg, None, robots=Robots(hosts, government_hosts=frozenset({host})), hosts=hosts)
    base = ds.entry.source.api_url
    term = f"({eutils.year_term(cfg.term, 2019)}) AND Bartonella[tiab]"
    total, ids = eutils.parse_search(get(eutils.search_url(base, cfg.database, term, 5)).content)
    assert total > 0 and ids
    records = eutils.parse_records(get(eutils.fetch_url(base, cfg.database, ids)).content)
    assert {r["pmid"] for r in records} == set(ids)
    for r in records:
        assert r["article_title"] and eutils.publication_year(r)
        assert "Case Reports" in (r["publication_type_list"] or "")
