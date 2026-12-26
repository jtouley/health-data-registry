"""Adding a setting to an adapter config must not change the method digest, and so the snapshot identity, of a source
that doesn't set it (#603): a field added later is declared ``Annotated[<type>, LATER]`` (source_config)."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Annotated, Any, get_args

import pytest
from pydantic import BaseModel, Field

from health_data_registry.adapters import TYPES, method_digest
from health_data_registry.source_config import LATER, Strict
from tests.adapters.helpers import entry

# The fields every config has always written into its method digest. Never add a new field to this set.
ALWAYS_WRITTEN: dict[str, set[str]] = {
    "AtlasPlusConfig": {"codebook_url", "notes_url", "request", "row_width"},
    "AtlasPlusRequest": {"bodies", "encoding", "method"},
    "BodyParam": {"at", "each", "first", "last"},
    "ColumnSum": {"parts", "total"},
    "DashboardExportConfig": {"atlasplus", "flavour"},
    "DoiConfig": set(),
    "OpenAlexSeed": {"source", "column", "id"},
    "OpenAlexConfig": {
        "seeds",
        "lookups",
        "store_of",
        "select",
        "ids_per_request",
        "daily_budget_usd",
        "account_reserve_usd",
        "request_cost_usd",
        "recheck_days",
    },
    "EutilsConfig": {
        "also_known_as",
        "database",
        "first_year",
        "ids_per_search",
        "records_per_fetch",
        "term",
    },
    "FileField": {"field", "pattern"},
    "HtmlTableConfig": {"caption", "header_separator", "listing", "row_field", "shape", "table_selector"},
    "HttpsCsvConfig": set(),
    "HttpsFileConfig": {
        "encoding",
        "expected_sha256",
        "format",
        "header_row",
        "header_rows_above",
        "header_separator",
        "json_records",
        "max_document_bytes",
        "max_members",
        "max_ratio",
        "max_rows",
        "max_uncompressed_bytes",
        "printed_fields",
        "query_years",
        "row_field",
        "sheet",
        "skip_footer_rows",
        "zip_member",
    },
    "ItemNumber": {"field", "field_pattern", "heading", "link_text_pattern", "number_like"},
    "JsonRecords": {"array_field", "arrays", "document_fields"},
    "LabelColumn": {"column", "field"},
    "LinkedFiles": {"field", "link_text_pattern", "max_files"},
    "ListingConfig": {
        "expected",
        "fields",
        "first_page",
        "item_link_selector",
        "item_number",
        "item_path_pattern",
        "item_year_group",
        "max_pages",
        "page_selector",
        "page_size",
        "results_count_pattern",
        "results_count_selector",
        "sessions",
        "url_template",
        "years",
    },
    "ListingYears": {"first", "last"},
    "NumberedHeading": {"field", "pattern", "title"},
    "ODataConfig": {"max_pages"},
    "PageField": {"pattern", "selector"},
    "PageParameters": {"always", "fields", "places", "values"},
    "PageTemplate": {"live_max_pages", "live_seconds_per_page", "max_pages", "parameters", "url_template"},
    "PdfLines": {
        "char_spacing",
        "column_pattern",
        "first_measure",
        "label_below",
        "measure_header",
        "measures",
        "skip_white_text",
        "strata",
        "strata_heading",
        "title",
    },
    "PdfLive": {"max_documents", "order_by"},
    "PdfTableConfig": {
        "index_link_pattern",
        "item_pages",
        "layout",
        "live",
        "max_documents",
        "max_pdf_bytes",
        "max_pdf_pages",
        "reconcile",
        "table",
    },
    "PdfTableSpec": {
        "allow_blank",
        "cells",
        "group_header",
        "header_separator",
        "header_words",
        "label_header",
        "lines",
        "section_rows",
        "suppression_marks",
        "trailing_total",
    },
    # new with cells: periods; no source without it can reach it
    "PdfPeriods": {"columns", "group_before", "headings", "label_below", "notes_start"},
    # new with cells: titled; no source without it can reach them
    "PdfTitled": {"furniture", "headings", "label_below", "tables"},
    "PdfTitledOutcome": {"estimate", "estimate_header", "interval", "name"},
    "PdfTitledTable": {"blocks", "pages", "report", "rows", "table", "title"},
    "PostRequest": {"bodies", "encoding", "method", "params"},
    "PrintedField": {"field", "pattern", "row"},
    "QueryYears": {"echo_field", "first", "last", "param"},
    "Reconcile": {"column_sums", "columns", "max_failed_rows", "tolerance", "total_rows"},
    "SectionLevel": {"field", "pattern"},
    "SectionRows": {"field", "pattern"},
    "SocrataAskBy": {"date_field", "place_field", "place_values"},
    "SocrataConfig": {"page_size"},
    "TableauConfig": set(),
}

WHAT_TO_DO = """{model}: the fields written into every method digest differ from the recorded set.
New field: declare it `name: Annotated[<type>, LATER] = <default>` (source_config.LATER), so it is left out while it
equals its default and no stored snapshot changes identity; do not add it to ALWAYS_WRITTEN.
Field without a default, or a whole new config model: record it here only if no existing source can reach it.
Removed or renamed field: it changes the digest of every source of that type; don't, unless that is the intent."""


def _classes(annotation: Any) -> Iterator[type[BaseModel]]:
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        yield annotation
    for inner in get_args(annotation):
        yield from _classes(inner)


def _config_models() -> dict[str, type[BaseModel]]:
    """Every model a registered type's config can hold, the config itself included."""
    found: dict[str, type[BaseModel]] = {}
    todo: list[type[BaseModel]] = [t.config_model for t in TYPES.values()]
    while todo:
        model = todo.pop()
        if model.__name__ in found:
            assert found[model.__name__] is model, f"two config models are named {model.__name__}"
            continue
        found[model.__name__] = model
        todo += [c for f in model.model_fields.values() for c in _classes(f.annotation)]
    return found


def test_every_config_model_uses_the_one_serializer() -> None:
    for name, model in _config_models().items():
        assert issubclass(model, Strict), f"{name} is not Strict, so a LATER mark on it would be ignored"
        own = set(model.__pydantic_decorators__.model_serializers)
        assert own == set(Strict.__pydantic_decorators__.model_serializers), (
            f"{name} declares its own model_serializer, which replaces Strict's: mark the field LATER instead"
        )


def test_a_field_added_without_the_mark_is_caught() -> None:
    models = _config_models()
    assert set(models) == set(ALWAYS_WRITTEN), WHAT_TO_DO.format(
        model=", ".join(sorted(set(models) ^ set(ALWAYS_WRITTEN)))
    )
    for name, model in sorted(models.items()):
        written = {n for n, f in model.model_fields.items() if LATER not in f.metadata}
        assert written == ALWAYS_WRITTEN[name], WHAT_TO_DO.format(model=name)


class _Inner(Strict):
    old: int = 1
    new: Annotated[int, LATER] = 2


class _Outer(Strict):
    inner: _Inner
    added: Annotated[list[str], LATER] = Field(default_factory=list)


def test_a_marked_field_is_written_only_off_its_default_nested_too() -> None:
    assert _Outer(inner=_Inner()).model_dump() == {"inner": {"old": 1}}
    assert _Outer(inner=_Inner(new=2), added=[]).model_dump(mode="json") == {"inner": {"old": 1}}
    assert _Outer(inner=_Inner(new=3), added=["a"]).model_dump(mode="json") == {
        "inner": {"old": 1, "new": 3},
        "added": ["a"],
    }


@pytest.mark.parametrize(
    "kind,block,setting,default,other",
    [
        ("https_file", {"format": "csv"}, "delimiter", ",", "|"),
        ("https_file", {"format": "csv"}, "section_rows", [], [{"field": "s", "pattern": "Sex"}]),
        ("socrata", {}, "max_pages", 10_000, 9),
    ],
)
def test_the_digest_changes_only_off_the_default(
    kind: str, block: dict[str, Any], setting: str, default: Any, other: Any
) -> None:
    unset = method_digest(entry(kind, block))
    assert method_digest(entry(kind, {**block, setting: default})) == unset
    assert method_digest(entry(kind, {**block, setting: other})) != unset
