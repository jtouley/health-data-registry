"""Shared by tests/test_tableau.py and the tests that import from it (moved out of that test module as-is)."""

from __future__ import annotations

import dataclasses
import hashlib
import json
from datetime import UTC, datetime
from typing import Any

from health_data_registry.adapters import tableau as tb
from health_data_registry.registry import CatalogEntry, Dataset
from health_data_registry.store import RawFetch


def _words(suppressed_by: dict[str, str] | None, words: list[str] | None) -> list[str]:
    """A view with a marker field declares its words; "<16" unless a test names others."""
    if words is not None:
        return words
    return ["<16"] if suppressed_by else []


def entry(
    worksheets: dict[str, str],
    views: tuple[str, ...] = ("TB",),
    suppressed_by: dict[str, str] | None = None,
    period: str | None = None,
    suppression_words: list[str] | None = None,
) -> CatalogEntry:
    return CatalogEntry.model_validate({
        "id": "toy_dashboard", "title": "Toy dashboard", "agency": "City", "publisher": "City health department",
        "level": "city", "research_areas": ["infectious_disease"], "years": {"start": 2019},
        "geography": ["city"], "shape": "rate_table", "grain": "One row per place and year.", "refresh": "annual",
        "licence": {"id": "no-terms-stated", "redistribution": False, "terms_url": "https://example.gov/"},
        "citation": "City.", "codebook_url": "https://example.gov/",
        "source": {"portal": "tableau", "host": "dash.example.gov", "dataset": "Toy", "government_host": True,
                   "browser": True, "landing_url": "https://dash.example.gov/views/Toy/Main",
                   "api_url": "https://dash.example.gov/views/Toy",
                   "tableau": {"views": [{"view": v, "worksheets": worksheets,
                                          "suppressed_by": suppressed_by or {},
                                          "suppression_words": _words(suppressed_by, suppression_words),
                                          "period": period} for v in views]}},
        "contract": "contracts/toy_dashboard.odcs.yaml", "semantic_model": "semantic/toy_dashboard.yaml",
        "status": "draft",
    })  # fmt: skip


def raw(url: str, body: bytes) -> RawFetch:
    return RawFetch(url=url, content=body, sha256=hashlib.sha256(body).hexdigest(),
                    retrieved_at=datetime(2026, 11, 24, tzinfo=UTC))  # fmt: skip


DATA = {
    "integer": [2019, 2020, 120, 95, 40, 3],
    "real": [1500.5, 1484.25, 505.75],
    "cstring": ["Detroit", "Michigan", "<6", "12", "Feb 10, 2026"],
}


def col(caption: str | None, dtype: str | None, panes: list[int], cols: list[int]) -> dict[str, Any]:
    c: dict[str, Any] = {"paneIndices": panes, "columnIndices": cols, "fn": "[x]"}
    if caption is not None:
        c["fieldCaption"] = caption
    if dtype is not None:
        c["dataType"] = dtype
    return c


def pane(*columns: tuple[list[int], list[int]]) -> dict[str, Any]:
    return {"vizPaneColumns": [{"valueIndices": v, "aliasIndices": a} for v, a in columns]}


def _filters(filters: tuple[tuple[Any, ...], ...]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    listed: dict[str, list[dict[str, Any]]] = {}
    for f, value, on, *selected in filters:
        one = {"s": selected[0] if selected else True, "t": [{"v": value}]}
        if selected and f in listed:
            listed[f].append(one)
            continue
        tuples = [one]
        out.append({"fieldCaption": f, "targetSheets": list(on), "table": {"tuples": tuples}})
        if selected:
            listed[f] = tuples
    return out


def boot(
    sheets: dict[str, Any],
    data: dict[str, list[Any]] | None = None,
    *,
    zones: tuple[str, ...] = (),
    filters: tuple[tuple[Any, ...], ...] = (),
    titles: tuple[str, ...] = (),
) -> bytes:
    """A made-up bootstrapSession answer. ``filters``: (field, selected value, the worksheets it applies to), or
    with a fourth item saying whether the value is selected, to list a filter's values together; ``titles``: the text boxes the dashboard draws."""
    first = {
        "sheetName": "TB",
        "worldUpdate": {"applicationPresModel": {"workbookPresModel": {"dashboardPresModel": {
            "zones": {str(i): {"worksheet": z} for i, z in enumerate(zones)} | {"99": {"name": "a text zone"}}
        }}}},
    }  # fmt: skip
    data = DATA if data is None else data
    second = {"secondaryInfo": {"presModelMap": {
        "dataDictionary": {"presModelHolder": {"genDataDictionaryPresModel": {"dataSegments": {
            "0": {"dataColumns": [{"dataType": k, "dataValues": v} for k, v in data.items()]}
        }}}},
        "vizData": {"presModelHolder": {"genPresModelMapPresModel": {"presModelMap": {
            name: {"presModelHolder": {"genVizDataPresModel": {"paneColumnsData": cd}}} for name, cd in sheets.items()
        }}}},
    }}}  # fmt: skip
    if filters:
        second["filtersJson"] = json.dumps(_filters(filters))
    if titles:
        second["text"] = [{"dashboardText": {"caption": t}} for t in titles]
    out = ""
    for chunk in (first, second):
        text = json.dumps(chunk)
        out += f"{len(text)};{text}"
    return out.encode()


def as_synthetic(ds: Dataset, body: bytes) -> Dataset:
    """The source with the synthetic worksheet's layout in place of the live one."""
    spec = ds.entry.source.tableau
    assert spec is not None
    sheets = tb.read_worksheets(body)
    views = [
        v.model_copy(update={"worksheets": {n: sheets[n].layout_hash for n in v.worksheets}})
        for v in spec.views
    ]
    source = ds.entry.source.model_copy(update={"tableau": spec.model_copy(update={"views": views})})
    return dataclasses.replace(ds, entry=ds.entry.model_copy(update={"source": source}))
