"""The registered adapter types (ADR 0016): each a generic reader plus its declared capabilities.

The set is closed: a new type is a new ADR, a new entry here and in source_config.TYPE_NAMES (a test checks they
agree). Existing readers keep their own module functions; the entries below only adapt them to ``Read``.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any

from health_data_registry.adapters import DOCUMENT_FIELDS, AdapterType, Page, Read, register
from health_data_registry.source_config import CONFIG_MODELS


def _socrata(read: Read) -> Iterator[Page]:
    from health_data_registry.adapters import socrata

    if read.config.tables:
        return socrata.table_pages(read.entry, read.get, read.config.tables, max_rows=read.max_rows,
                                   page_size=read.config.page_size, max_pages=read.config.max_pages)  # fmt: skip
    where = socrata.scope_where(read.scope, read.config.ask_by.date_field) if read.scope else None
    return socrata.pages(read.entry, read.get, max_rows=read.max_rows, fields=read.fields,
                         page_size=read.config.page_size, select=read.config.select,
                         max_pages=read.config.max_pages, where=where)  # fmt: skip


def _socrata_paths(entry: Any) -> list[str]:
    tables = entry.source.config().tables
    if tables:
        return [p for t in tables for p in (f"/api/views/{t.id}.json", f"/resource/{t.id}.json")]
    return [f"/api/views/{entry.source.dataset}.json"]


def _odata(read: Read) -> Iterator[Page]:
    from health_data_registry.adapters import odata

    return odata.pages(read.entry, read.get, max_rows=read.max_rows, max_pages=read.config.max_pages)


def _https_csv(read: Read) -> Iterator[Page]:
    from health_data_registry.adapters import https_csv

    return https_csv.pages(read.entry, read.get, max_rows=read.max_rows, fields=read.fields)


def _tableau(read: Read) -> Iterator[Page]:
    from health_data_registry.adapters import tableau

    return tableau.pages(read.entry, read.get, max_rows=read.max_rows, fields=read.fields)


def _lazy(module: str, name: str) -> Callable[..., Any]:
    def call(*args: Any, **kwargs: Any) -> Any:
        import importlib

        return getattr(importlib.import_module(f"health_data_registry.adapters.{module}"), name)(
            *args, **kwargs
        )

    return call


register(
    AdapterType(
        "socrata", CONFIG_MODELS["socrata"], _socrata, _lazy("socrata", "publisher_fields"),
        own_paths=_socrata_paths,
        scoped_pages=True,  # the states and years a question names, where the catalog declares ask_by
        load_state=_lazy("socrata", "load_state"),
    )
)  # fmt: skip
register(AdapterType("odata", CONFIG_MODELS["odata"], _odata, _lazy("odata", "publisher_fields")))
register(
    AdapterType(
        "https_csv", CONFIG_MODELS["https_csv"], _https_csv, _lazy("https_csv", "publisher_fields"),
        reads_files=True,
    )
)  # fmt: skip
register(
    AdapterType(
        "https_file", CONFIG_MODELS["https_file"], _lazy("https_file", "pages"), _lazy("https_file", "publisher_fields"),
        accept="text/csv, application/vnd.openxmlformats-officedocument.spreadsheetml.sheet, application/zip, application/json, */*;q=0.5",
        adds_fields=DOCUMENT_FIELDS,
        takes_request=True,  # ADR 0021: a declared POST for a download served only to a POST
    )
)  # fmt: skip
register(
    AdapterType(
        "html_table", CONFIG_MODELS["html_table"], _lazy("html_table", "pages"), _lazy("html_table", "publisher_fields"),
        accept="text/html, application/xhtml+xml;q=0.9", follows_redirects=False, adds_fields=DOCUMENT_FIELDS,
        scoped_pages=True,  # a page template's parameters (html_table.pages)
    )
)  # fmt: skip
register(
    AdapterType(
        "pdf_table", CONFIG_MODELS["pdf_table"], _lazy("pdf_table", "pages"), _lazy("pdf_table", "publisher_fields"),
        accept="text/html, application/pdf;q=0.9", adds_fields=DOCUMENT_FIELDS,
    )
)  # fmt: skip
register(
    AdapterType(
        "tableau", CONFIG_MODELS["tableau"], _tableau, _lazy("tableau", "publisher_fields"),
        browser_capture=("/bootstrapSession/",),  # the answer that carries a view's data
    )
)  # fmt: skip
register(
    AdapterType(
        "dashboard_export", CONFIG_MODELS["dashboard_export"], _lazy("dashboard_export", "pages"),
        _lazy("dashboard_export", "publisher_fields"),
        accept="application/json", adds_fields=(*DOCUMENT_FIELDS, "record_kind"),
        takes_request=True,  # ADR 0023: AtlasPlus's data service answers only a declared POST
        resends_timed_out_request=False,  # each send starts another long query on CDC's server
        own_paths=lambda entry: entry.source.own_read_paths,  # the codebook and notes, exact paths only
    )
)  # fmt: skip
register(
    AdapterType(
        "eutils", CONFIG_MODELS["eutils"], None, None, accept="application/xml, application/json",
        checks_layout_on_read=True, runner="harvest",
        selects_by_term=True, build_command="health-data-registry ingest {source} --years <year>",
    )
)  # fmt: skip
register(
    AdapterType(
        "doi", CONFIG_MODELS["doi"], None, None, checks_layout_on_read=True, runner="harvest",
        host_is_publisher=False, build_command="health-data-registry harvest-doi {conference} --year <year>",
    )
)  # fmt: skip
