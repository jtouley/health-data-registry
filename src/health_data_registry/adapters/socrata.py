"""Socrata (SODA 2.x) adapter, e.g. data.cdc.gov.

Pages with $limit/$offset ordered by the row id so pages never overlap or skip, and reads the column
metadata (/api/views/<id>.json) for the nightly check that a source still matches its contract.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import replace
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from health_data_registry.access import redact_url
from health_data_registry.adapters import Fetcher, GuardTable, LayoutError, Page, not_objects
from health_data_registry.adapters.row_guard import is_age_group, is_identifier, person_kind
from health_data_registry.fetch import MAX_URL_LENGTH
from health_data_registry.registry import CatalogEntry
from health_data_registry.source_config import SocrataConfig, SocrataTable
from health_data_registry.store import RawFetch

PAGE_SIZE = 50_000


# The widest offset a load's link is measured at before its first page, so the choice to name the contract's columns
# never depends on how far a load has paged (an offset of 0 is one digit; this is twelve).
_MAX_OFFSET = 10**12 - 1


def page_url(api_url: str, *, limit: int, offset: int, fields: list[str] | None = None) -> str:
    parts = urlsplit(api_url)
    query = [(k, v) for k, v in parse_qsl(parts.query) if k not in ("$limit", "$offset", "$order", "$select")]
    if any("`" in f for f in fields or ()):
        # The names are quoted with backticks below, so one inside a name would end the quote (SoQL injection).
        raise ValueError("a Socrata field name can't contain a backtick")
    paging = [("$order", ":id"), ("$limit", str(limit)), ("$offset", str(offset))]
    # Only the columns the contract reads: the rest are never used, so they aren't fetched. Each name is quoted with
    # backticks, so a publisher field named after a SoQL keyword (NHANES's `group`) is read as a field.
    select = [("$select", ",".join(f"`{f}`" for f in sorted(fields)))] if fields else []
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query + select + paging), ""))


def selected_fields(
    entry: CatalogEntry, fields: list[str] | None, *, select: str = "contract", page_size: int = PAGE_SIZE
) -> list[str] | None:
    """The columns every page of one load names in ``$select``, decided once, before the first page.

    ``select: all`` (declared in the catalog's ``socrata`` block) sends no ``$select``: every publisher column is
    fetched, and staging still reads only the contract's. Otherwise the contract's columns are named, and a list
    too long for one link the fetcher accepts (fetch.MAX_URL_LENGTH) at any offset the load can reach is refused,
    never widened quietly.
    """
    if select == "all":
        return None
    if fields and len(page_url(entry.source.api_url, limit=page_size, offset=_MAX_OFFSET, fields=fields)) > (
        MAX_URL_LENGTH
    ):
        raise ValueError(
            f"{entry.id}: the contract reads {len(fields)} columns, too many to name in one link. To fetch every "
            "column the publisher serves instead, set `socrata: {select: all}` in its catalog entry."
        )
    return fields


MAX_PAGES = 10_000


_CODE = re.compile(r"[a-z]{2}|\d{4}")


def scope_where(scope: Mapping[str, frozenset[str]], date_field: str) -> str:
    """A scoped read's filter (live.page_scope): the states, and for `date_field` the years, the question names.
    Only two-letter codes and four-digit years ever reach the query, and only fields the catalog declares."""
    parts = []
    for field, values in sorted(scope.items()):
        if not values or not all(_CODE.fullmatch(v) for v in values):
            raise ValueError("a scoped read takes two-letter state codes and four-digit years only")
        if field == date_field:
            first, last = int(min(values)), int(max(values))
            parts.append(f"{field} >= '{first}-01-01' AND {field} < '{last + 1}-01-01'")
        else:
            parts.append(f"{field} in ({','.join(repr(v) for v in sorted(values))})")
    return " AND ".join(parts)


def narrowed(api_url: str, where: str) -> str:
    """The source's link with `where` added to whatever filter it already declares."""
    parts = urlsplit(api_url)
    query = dict(parse_qsl(parts.query))
    query["$where"] = f"({query['$where']}) AND {where}" if "$where" in query else where
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))


class SocrataPageLimitError(LayoutError):
    """A Socrata source returned more pages than its configured max_pages limit allows."""

    code = "too_many_pages"
    next_step = (
        "This source returned more pages than its configured max_pages limit allows. Raise socrata.max_pages in "
        "its catalog entry if the dataset grew."
    )


def load_json(content: bytes, source_id: str, url: str) -> Any:
    """A publisher's JSON reply (also read by the OData type); anything that isn't readable JSON is refused."""
    try:
        return json.loads(content)
    except (ValueError, RecursionError) as e:  # not JSON, not text, a number too long, or nested too deeply
        raise LayoutError(f"{source_id}: invalid JSON from {redact_url(url)}") from e


def rows_of(
    values: list[Any], row: Callable[[dict[str, Any]], dict[str, Any]], source_id: str, url: str
) -> tuple[list[dict[str, Any]], tuple[dict[str, str], ...]]:
    """The rows of a JSON array (each made by ``row``) and the entries set aside because they aren't objects."""
    try:
        return [row(v) for v in values if isinstance(v, dict)], not_objects(values)
    except RecursionError as e:  # readable, but too deep to write back out as text
        raise LayoutError(f"{source_id}: a record nested too deeply from {redact_url(url)}") from e


def pages(
    entry: CatalogEntry,
    fetcher: Fetcher,
    *,
    max_rows: int | None = None,
    fields: list[str] | None = None,
    page_size: int | None = None,
    select: str = "contract",
    max_pages: int = MAX_PAGES,
    where: str | None = None,
) -> Iterator[Page]:
    api_url = entry.source.api_url if where is None else narrowed(entry.source.api_url, where)
    size = PAGE_SIZE if page_size is None else page_size
    fields = selected_fields(entry, fields, select=select, page_size=size)
    offset = 0
    fetched = 0
    while True:
        limit = size if max_rows is None else min(size, max_rows - offset)
        if limit <= 0:
            return
        if fetched >= max_pages:
            raise SocrataPageLimitError(f"{entry.id}: Socrata pagination exceeded {max_pages} pages")
        raw = fetcher(page_url(api_url, limit=limit, offset=offset, fields=fields))
        fetched += 1
        records = load_json(raw.content, entry.id, raw.url)
        if not isinstance(records, list):
            raise LayoutError(f"{entry.id}: expected a JSON array from {redact_url(raw.url)}")
        if max_rows is not None:
            # A publisher may send more than $limit; a read capped at max_rows keeps no more than that. An uncapped
            # one keeps every row sent, and the offset below counts them all, so none is skipped or asked twice.
            records = records[: max_rows - offset]
        rows, rejected = rows_of(records, _flat, entry.id, raw.url)
        yield Page(fetch=raw, records=rows, rejected=rejected)
        if len(records) < limit:
            return
        offset += len(records)


def _flat(record: dict[str, Any]) -> dict[str, Any]:
    # Socrata returns nested objects for location/url columns; keep them as JSON text, unchanged.
    return {
        k: (json.dumps(v, sort_keys=True) if isinstance(v, dict | list) else v) for k, v in record.items()
    }


# The fields of the records of a source that is many datasets (socrata.tables): a ``column`` record per column of
# each dataset, from its metadata, and a ``row`` record holding one publisher row, as sent, as JSON text. A row record
# also names the sha256 of the two responses it was read from (its dataset's column list and its page): with hundreds
# of responses a load, the whole list on every row is too long for dbt to carry.
TABLE_FIELDS = (
    "record_kind", "table_id", "field", "column_name", "position", "data_type", "publisher_row",
    "row_sha256",
)  # fmt: skip


def _column_records(table: str, fetcher: Fetcher, host: str) -> tuple[RawFetch, list[dict[str, Any]]]:
    raw = fetcher(f"https://{host}/api/views/{table}.json")
    meta = load_json(raw.content, table, raw.url)
    columns = meta.get("columns") if isinstance(meta, dict) else None
    keys = ("fieldName", "name", "dataTypeName")
    if not isinstance(columns, list) or any(
        not isinstance(c, dict) or any(k not in c for k in keys) for c in columns
    ):
        raise LayoutError(f"{table}: malformed columns list from {redact_url(raw.url)}")
    records = [
        dict(
            zip(
                TABLE_FIELDS,
                ("column", table, str(c["fieldName"]), str(c["name"]), str(i), str(c["dataTypeName"])),
                strict=False,
            )
        )
        for i, c in enumerate(columns)
        if not str(c["fieldName"]).startswith(":")
    ]
    return raw, records


def _title_groups_the_ages(field: str, title: str) -> bool:
    """Whether a field name reads as a person's age only because it can't write what its title does: the title is
    an age group ("Age <5 years", "All ages"; "age_lt_5" and "all_ages" as field names) and nothing else of a
    person's."""
    return (
        person_kind(field) == "age"
        and not is_identifier(field)
        and is_age_group(title)
        and person_kind(title) is None
    )


def _guard_tables(
    table: str, names: Mapping[str, str], rows: Sequence[Mapping[str, Any]]
) -> tuple[GuardTable, ...]:
    """A listed dataset for the person-level guard, twice: under its column titles, and under its field names as any
    Socrata source is read, leaving out a field name only where its title says it is an age group."""
    fields = list(dict.fromkeys([*names, *(k for r in rows for k in r)]))
    titled = [{names.get(k, k): v for k, v in r.items()} for r in rows]
    titles = list(dict.fromkeys(names.get(f, f) for f in fields))
    named = [f for f in fields if not _title_groups_the_ages(f, names.get(f, f))]
    return (GuardTable(table, titles, titled), GuardTable(table, named, rows))


def table_pages(
    entry: CatalogEntry,
    fetcher: Fetcher,
    tables: Sequence[SocrataTable],
    *,
    max_rows: int | None = None,
    page_size: int | None = None,
    max_pages: int = MAX_PAGES,
) -> Iterator[Page]:
    """Every listed dataset in turn: its column list, then its rows, each row kept whole as the publisher sent it
    (no $select), with the dataset's id beside it. A row is kept as JSON text, where the person-level guard can't
    see its columns, so each page also hands the guard the publisher's own table (hard rule 4), under the
    publisher's column names. A listed dataset that answers no rows on an uncapped load is refused by name."""
    host = entry.source.host
    left = max_rows
    for table in tables:
        if left is not None and left <= 0:
            return
        raw, columns = _column_records(table.id, fetcher, host)
        names = {c["field"]: c["column_name"] for c in columns}
        yield Page(fetch=raw, records=columns, tables=_guard_tables(table.id, names, []))
        sent = 0
        where = None if table.mmwr_year is None else f"mmwr_year='{table.mmwr_year}'"
        source = entry.source.model_copy(update={"api_url": f"https://{host}/resource/{table.id}.json"})
        for page in pages(
            entry.model_copy(update={"source": source}), fetcher, max_rows=left, page_size=page_size,
            select="all", max_pages=max_pages, where=where,
        ):  # fmt: skip
            left = None if left is None else left - len(page.records)
            sent += len(page.records)
            yield replace(
                page,
                tables=_guard_tables(table.id, names, page.records),
                records=[
                    {
                        "record_kind": "row",
                        "table_id": table.id,
                        "publisher_row": json.dumps(r, ensure_ascii=False),
                        "row_sha256": f"{raw.sha256} {page.fetch.sha256}",
                    }
                    for r in page.records
                ],
            )
        if max_rows is None and not sent:
            raise LayoutError(
                f"{entry.id}: dataset {table.id} is listed but sent no rows, so the load would be missing its "
                "conditions for that year"
            )


def table_fields(entry: CatalogEntry, fetcher: Fetcher, tables: Sequence[SocrataTable]) -> set[str]:
    """The drift check of a many-dataset source: every listed dataset still publishes a column list."""
    for table in tables:
        _column_records(table.id, fetcher, entry.source.host)
    return set(TABLE_FIELDS)


def metadata_path(entry: CatalogEntry) -> str:
    return f"/api/views/{entry.source.dataset}.json"


def metadata_url(entry: CatalogEntry) -> str:
    return f"https://{entry.source.host}{metadata_path(entry)}"


def _listed_tables(entry: CatalogEntry) -> tuple[SocrataTable, ...]:
    """The datasets of a source that is many datasets; none for any other."""
    config = entry.source.config()
    return config.tables if isinstance(config, SocrataConfig) else ()


def count_url(api_url: str) -> str:
    """The link that asks how many rows the source's own link selects: its filter is kept, its paging and columns
    are not. A grouped or whole-query link is refused, since its pages are not rows of the table."""
    parts = urlsplit(api_url)
    query = [(k, v) for k, v in parse_qsl(parts.query) if k not in ("$limit", "$offset", "$order", "$select")]
    if any(k in ("$group", "$having", "$query") for k, _ in query):
        raise ValueError("a grouped Socrata link has no row count to compare with")
    query.append(("$select", "count(*) AS n"))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))


def load_state(entry: CatalogEntry, fetcher: Fetcher) -> tuple[int, int]:
    """When the publisher last changed the table's rows (rowsUpdatedAt) and how many rows it says the source's
    link selects now. Raises when either can't be read, and for a source read from many datasets: its own link
    names one of them, so that count is not the load's."""
    if _listed_tables(entry):
        raise ValueError(f"{entry.id}: read from many datasets, so there is no one row count to compare with")
    meta = fetcher(metadata_url(entry))
    updated = load_json(meta.content, entry.id, meta.url)["rowsUpdatedAt"]
    counted = fetcher(count_url(entry.source.api_url))
    [row] = load_json(counted.content, entry.id, counted.url)
    return int(updated), int(row["n"])


def publisher_fields(entry: CatalogEntry, fetcher: Fetcher) -> set[str]:
    """The field names the publisher serves today, for the contract drift check."""
    if tables := _listed_tables(entry):
        return table_fields(entry, fetcher, tables)
    raw = fetcher(metadata_url(entry))
    meta = load_json(raw.content, entry.id, raw.url)
    if not isinstance(meta, dict):
        raise LayoutError(f"{entry.id}: expected a JSON object from {redact_url(raw.url)}")
    columns = meta.get("columns", [])
    if not isinstance(columns, list) or any(not isinstance(c, dict) or "fieldName" not in c for c in columns):
        raise LayoutError(f"{entry.id}: malformed columns list from {redact_url(raw.url)}")
    return {str(c["fieldName"]) for c in columns if not str(c["fieldName"]).startswith(":")}
