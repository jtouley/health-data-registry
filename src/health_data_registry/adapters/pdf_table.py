"""pdf_table adapter type: text PDFs linked from an index page, or each from its own declared item page, their
tables rebuilt from geometry or read from their drawn cell grid (pdf_tables.py).

The index page is the catalog entry's ``api_url``. Every link on it is resolved against the page, normalised, and
kept only when its whole path matches ``index_link_pattern`` and it is inside the source's own scope; more matching
links than ``max_documents`` means the page changed, and is refused. Each PDF's raw bytes are kept; its records are
one per table row, keyed by the printed group (when the table has one) and label headers and each value column's printed header, every
value exactly as printed (thousands separators and suppression marks kept). What a row means (a total row, a
period, the area it covers) is decided in staging and the contract, never here.

Facts a report prints once (its title year, the area it says it covers) are read by the source's ``parse``
extensions from the document's text, as printed, and added to each of its rows; what they mean is staging's and the
contract's business.

``table.cells: titled`` reads tables found by their captions on declared pages (pdf_titled.py).

``layout: wide`` gives one record per table row, keyed by each printed column header; ``layout: long`` gives one
record per printed cell (its group, label, ``column_header`` and ``cell_text``), for tables whose column headers
change from report to report, so a period header is parsed in staging, one row to one row. Either way the core's
row guard checks the table by its own printed headers. A ``reconcile`` block checks the table against its own
printed totals (reconcile.py) and records the failed checks as ``failed_checks`` (a JSON array of sentences: on
each row in the wide layout, on the cell of the column a check concerns in the long layout); every row also carries
the provenance of its document (``document_url``, ``document_sha256``, ``document_retrieved_at``). Two value
columns printing the same header are refused: one would overwrite the other.

With ``item_pages``, the catalog declares each report's landing page instead (a reviewed list, for a publisher
whose own listings leave part of the series out, as CDC Stacks does for the NNDSS annual tables): each page is
fetched and must link exactly one report matching ``index_link_pattern`` inside the source's scope, and is kept
like the index page. ``table.cells: ruled`` reads a table whose every cell is a drawn box from the grid itself;
``table.cells: lines`` reads one that prints a measure to a line with nothing drawn (pdf_lines.py), always long.

The index page is kept as a fetch of the snapshot with no records of its own (its bytes in the raw store, its
sha256 in the snapshot's identity and manifest), so a snapshot shows which index chose its reports. Every field a
report gives is handed on, not only the ones the contract reads (hard rule 15).

A live read parses each report in a child process (_read_live), so one report can't exhaust the server's memory
or hold it past its time; a stored load parses in this process.

A live read takes at most ``live.max_documents`` reports (newest first by the year in the file name, when the
catalog says so), and never more than the hosted deadline leaves time for (access.clamp_live).
"""

from __future__ import annotations

import contextlib
import functools
import math
import re
from collections.abc import Callable, Collection, Generator, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, cast
from urllib.parse import unquote, urlsplit

from health_data_registry import deadline
from health_data_registry.access import ScopeRefused, clamp_live, in_scope, normalise
from health_data_registry.adapters import (
    DOCUMENT_FIELDS,
    Fetcher,
    GuardTable,
    LayoutError,
    Page,
    Read,
    parse_page,
    with_document,
)
from health_data_registry.adapters.extensions import resolved
from health_data_registry.adapters.pdf_lines import LineSpec, parse_lines
from health_data_registry.adapters.pdf_periods import PeriodSpec, parse_periods
from health_data_registry.adapters.pdf_tables import (
    MAX_PARSE_S,
    PageGeometry,
    PdfLayoutError,
    TableSpec,
    lines,
    parse_ruled,
    parse_tables,
    read_pdf,
)
from health_data_registry.adapters.pdf_titled import Outcome, TitledRow, TitledSpec, parse_titled
from health_data_registry.adapters.reconcile import FAILED_CHECKS, Row, as_text, failed_cells
from health_data_registry.isolation import (
    DEFAULT_REPLY_MB,
    KILL_MARGIN_S,
    Isolation,
    IsolationRefused,
    Job,
    encode,
    limit_arenas,
    limit_child,
    quiet_output,
    scrub_environment,
)
from health_data_registry.registry import CatalogEntry
from health_data_registry.source_config import (
    LINE_FIELDS,
    LONG_FIELDS,
    TITLED_FIELDS,
    ExtensionUse,
    PdfLines,
    PdfPeriods,
    PdfTableConfig,
    PdfTitled,
    PdfTitledTable,
    compile_pattern,
    match_whole,
)

LIVE_SECONDS_PER_DOCUMENT = 20.0  # a paced request plus parsing: what one report costs a live read
_TITLED_PARSE_S = 90.0  # a long report's declared pages, some set as thousands of drawn glyph outlines
_YEAR_IN_NAME = re.compile(r"(?<!\d)((?:19|20)\d\d)(?!\d)")


def spec_of(cfg: PdfTableConfig) -> TableSpec:
    t = cfg.table
    return TableSpec(
        group_header=t.group_header,
        label_header=t.label_header,
        suppression_marks=frozenset(t.suppression_marks),
        trailing_total=compile_pattern(t.trailing_total, ignore_case=True) if t.trailing_total else None,
        allow_blank=t.allow_blank,
        header_words=frozenset(w.lower() for w in t.header_words),
        section_rows=compile_pattern(t.section_rows) if t.section_rows else None,
        noted_value=compile_pattern(t.noted_value) if t.noted_value else None,
    )


def _links(entry: CatalogEntry, cfg: PdfTableConfig, page: bytes, base: str) -> list[str]:
    """The report links on a page, in page order, each in scope and matching the pattern whole."""
    found: list[str] = []
    for el in parse_page(page).iter():
        if el.tag != "a" or "href" not in el.attrs:
            continue
        try:
            url = normalise(el.attrs["href"], base)
        except ScopeRefused:
            continue
        path = unquote(urlsplit(url).path)
        if match_whole(cfg.index_link_pattern, path) and in_scope(entry.source, url) and url not in found:
            found.append(url)
    return found


def item_pages(entry: CatalogEntry, cfg: PdfTableConfig) -> list[str]:
    """The declared item pages, normalised, in the catalog's order; one outside the source's scope is refused,
    never fetched, and two that normalise to the same page are refused (the report would be read twice)."""
    out: list[str] = []
    for url in cfg.item_pages:
        try:
            page = normalise(url)
        except ScopeRefused as e:
            raise LayoutError(f"{entry.id}: the item page {url} can't be read ({e})") from e
        if not in_scope(entry.source, page):
            raise LayoutError(f"{entry.id}: the item page {url} is outside this source's pages")
        if page in out:
            raise LayoutError(f"{entry.id}: the item page {url} is declared twice (as {page})")
        out.append(page)
    return out


def item_document(entry: CatalogEntry, cfg: PdfTableConfig, page: bytes, url: str) -> str:
    """The one report an item page links: none, or more than one, means the page changed. The report must sit
    under the item page's own path (``/view/cdc/251098`` names ``/view/cdc/251098/...``), so a reviewed page
    that comes to link another record's report is refused rather than read as the declared one."""
    found = _links(entry, cfg, page, url)
    if len(found) != 1:
        raise LayoutError(
            f"{entry.id}: the item page {url} links {len(found)} reports matching its pattern, not one; the page "
            "changed"
        )
    doc, own = urlsplit(found[0]), urlsplit(url)
    if doc.netloc != own.netloc or not doc.path.startswith(own.path.rstrip("/") + "/"):
        raise LayoutError(
            f"{entry.id}: the item page {url} links the report {found[0]}, which is not under the page itself; the "
            "page changed"
        )
    return found[0]


def documents(entry: CatalogEntry, cfg: PdfTableConfig, index: bytes, base: str) -> list[str]:
    """The report links on the index page, in page order, each in scope and matching the pattern whole."""
    found = _links(entry, cfg, index, base)
    if not found:
        raise LayoutError(
            f"{entry.id}: the index page links no report matching its pattern; the page changed"
        )
    if len(found) > cfg.max_documents:
        raise LayoutError(
            f"{entry.id}: the index page links {len(found)} reports, more than {cfg.max_documents}"
        )
    return found


def _newest_first(urls: list[str]) -> list[str]:
    def year(u: str) -> int:
        years = _YEAR_IN_NAME.findall(unquote(urlsplit(u).path.rsplit("/", 1)[-1]))
        return max((int(y) for y in years), default=0)

    return sorted(urls, key=year, reverse=True)


def document_text(geometry: Sequence[PageGeometry]) -> str:
    """The document's words as lines in reading order, top to bottom and left to right, page after page."""
    return "\n".join(" ".join(w.text for w in line) for page in geometry for line in lines(page.words))


def printed_facts(uses: Sequence[ExtensionUse], text: str, url: str) -> dict[str, str | None]:
    """What the document prints once (its title year, the area it says it covers), by the source's ``parse``
    extensions, each value as printed. Each extension is given the document's text and returns one record."""
    facts: dict[str, str | None] = {}
    for ext, args in resolved(uses, "parse"):
        got = [dict(r) for r in ext.run(args, text.encode("utf-8"), url)]
        if len(got) != 1:
            raise LayoutError(
                f"extension {ext.name} read {len(got)} sets of printed facts from {url}, not one"
            )
        for name, value in got[0].items():
            if name in facts:
                raise LayoutError(f"two extensions both read a printed fact named {name!r}")
            facts[name] = value
    return facts


@dataclass(frozen=True)
class Document:
    """One report read: its records (wide or long, printed facts and reconciliation added) and its table as
    printed, which the core's row guard checks by its own column headers whatever the layout."""

    records: list[dict[str, str | None]]
    table: GuardTable


def _facts(uses: Sequence[ExtensionUse], geometry: Sequence[PageGeometry], url: str) -> dict[str, str | None]:
    return printed_facts(uses, document_text(geometry), url) if uses else {}


def _no_clash(facts: Mapping[str, str | None], fields: Collection[str]) -> None:
    clash = sorted(set(facts) & set(fields))
    if clash:
        raise LayoutError(f"a printed fact is named like a table column ({', '.join(clash)})")


def line_spec(cfg: PdfTableConfig, declared: PdfLines) -> LineSpec:
    return LineSpec(
        title=compile_pattern(declared.title),
        measure_header=declared.measure_header,
        column=compile_pattern(declared.column_pattern),
        measures=compile_pattern(declared.measures),
        first_measure=declared.first_measure,
        strata_heading=compile_pattern(declared.strata_heading) if declared.strata_heading else None,
        strata=compile_pattern(declared.strata) if declared.strata else None,
        marks=frozenset(cfg.table.suppression_marks),
        label_below=compile_pattern(declared.label_below) if declared.label_below else None,
    )


Cells = Sequence[tuple[str, str | None]]


def _by_cell(
    rows: Sequence[tuple[dict[str, str | None], Cells]], facts: Mapping[str, str | None]
) -> tuple[list[dict[str, str | None]], list[dict[str, str | None]]]:
    """(a long record for each printed cell, each row as printed for the row guard)."""
    out: list[dict[str, str | None]] = []
    wide: list[dict[str, str | None]] = []
    for rec, cells in rows:
        wide.append({**rec, **dict(cells)})
        out += [{**rec, LONG_FIELDS[0]: column, LONG_FIELDS[1]: value, **facts} for column, value in cells]
    return out, wide


def _read_lines(
    cfg: PdfTableConfig, declared: PdfLines, content: bytes, uses: Sequence[ExtensionUse], url: str
) -> Document:
    """A report whose tables print one measure to a line: a record per printed value, with what is printed about it."""
    geometry = read_pdf(
        content,
        max_bytes=cfg.max_pdf_bytes,
        max_pages=cfg.max_pdf_pages,
        char_spacing=declared.char_spacing,
        skip_white_text=declared.skip_white_text,
    )
    rows = parse_lines(geometry, line_spec(cfg, declared))
    if not rows:
        raise LayoutError(
            "the report has no table the catalog declares, under a title it declares and with "
            f"{declared.measure_header or 'column'!r} headers; its layout changed"
        )
    facts = _facts(uses, geometry, url)
    _no_clash(facts, {*LINE_FIELDS, *LONG_FIELDS})
    said = [
        (r.title, r.heading, r.parent, r.label, r.measure, r.note, r.footnotes, str(r.page), str(n))
        for n, r in enumerate(rows, 1)
    ]
    printed = [
        ({k: v or None for k, v in zip(LINE_FIELDS, one, strict=True)}, r.cells)
        for one, r in zip(said, rows, strict=True)
    ]
    out, wide = _by_cell(printed, facts)
    fields = [*LINE_FIELDS, *dict.fromkeys(c for r in rows for c, _v in r.cells)]
    return Document(records=out, table=GuardTable(url or "report", fields, wide))


def _read_periods(
    cfg: PdfTableConfig, declared: PdfPeriods, content: bytes, uses: Sequence[ExtensionUse], url: str
) -> Document:
    """A report whose tables have period columns: a record per printed row and column."""
    geometry = read_pdf(content, max_bytes=cfg.max_pdf_bytes, max_pages=cfg.max_pdf_pages)
    spec = PeriodSpec(
        columns=tuple(declared.columns),
        marks=frozenset(cfg.table.suppression_marks),
        allow_blank=cfg.table.allow_blank,
        headings=compile_pattern(declared.headings) if declared.headings else None,
        label_below=compile_pattern(declared.label_below) if declared.label_below else None,
        notes_start=compile_pattern(declared.notes_start) if declared.notes_start else None,
        group_before=declared.group_before,
    )
    rows = parse_periods(geometry, spec)
    if not rows:
        raise LayoutError(
            f"the report has no table headed {' '.join(declared.columns)!r}; its layout changed"
        )
    facts = _facts(uses, geometry, url)
    _no_clash(facts, {*LINE_FIELDS, *LONG_FIELDS})
    said = [
        (r.title, r.section, r.group, r.label, "", "", r.notes, str(r.page), str(n))
        for n, r in enumerate(rows, 1)
    ]
    # only what the report prints for the row: a field it never fills is none of this source's fields
    printed = [
        (cast("dict[str, str | None]", {k: v for k, v in zip(LINE_FIELDS, one, strict=True) if v}), r.cells)
        for one, r in zip(said, rows, strict=True)
    ]
    out, wide = _by_cell(printed, facts)
    return Document(records=out, table=GuardTable(url or "report", [*LINE_FIELDS, *declared.columns], wide))


def _report_of(cfg: PdfTableConfig, url: str) -> str:
    """The declared item page a report's address sits under."""
    path = urlsplit(url).path
    found = [p for p in cfg.item_pages if path.startswith(urlsplit(p).path.rstrip("/") + "/")]
    if len(found) != 1:
        raise LayoutError(f"the report {url} is under no one declared item page")
    return found[0]


def _titled_spec(declared: PdfTitled, t: PdfTitledTable) -> TitledSpec:
    return TitledSpec(
        pages=tuple(t.pages),
        table=t.table,
        title=t.title,
        blocks=tuple(
            tuple(Outcome(o.name, o.estimate, o.interval, o.estimate_header) for o in block)
            for block in t.blocks
        ),
        rows=t.rows,
        first_row=t.first_row,
        last_row=t.last_row,
        headings=compile_pattern(declared.headings),
        furniture=compile_pattern(declared.furniture) if declared.furniture else None,
        groups=compile_pattern(declared.groups) if declared.groups else None,
        label_below=compile_pattern(declared.label_below) if declared.label_below else None,
    )


def _titled_rows(t: PdfTitledTable, row: TitledRow, before: int) -> Iterator[tuple[str | None, ...]]:
    """One printed row as TITLED_FIELDS, a record for each outcome; ``before``: the records already read."""
    for k, o in enumerate(t.blocks[row.block]):
        count, estimate, interval = row.cells[3 * k : 3 * k + 3]
        # a table not headed as declared: its columns are numbered, never named
        name = o.name if row.misheaded is None else f"not placed, outcome columns {k + 1}"
        unplaced = [*row.unplaced, *([row.misheaded] if row.misheaded else [])]
        yield (
            t.table, t.title, row.section, row.label, name, count, estimate, interval, o.estimate, o.interval,
            str(row.page), str(before + k + 1), "; ".join(unplaced) or None, row.headed[k],
        )  # fmt: skip


def _read_titled(
    cfg: PdfTableConfig, declared: PdfTitled, content: bytes, uses: Sequence[ExtensionUse], url: str
) -> Document:
    """A report whose declared tables are found by their captions: a record per printed row and outcome."""
    report = _report_of(cfg, url)
    tables = [t for t in declared.tables if t.report == report]
    wanted = frozenset({1, *(p for t in tables for p in t.pages)})  # page 1: what the report says of itself
    geometry = read_pdf(
        content,
        max_bytes=cfg.max_pdf_bytes,
        max_pages=cfg.max_pdf_pages,
        max_parse_s=_TITLED_PARSE_S,
        skip_white_text=report in cfg.table.skip_white_text,
        only_pages=wanted,
    )
    facts = _facts(uses, geometry, url)
    _no_clash(facts, TITLED_FIELDS)
    out: list[dict[str, str | None]] = []
    for t in tables:
        for row in parse_titled(geometry, _titled_spec(declared, t)):
            for said in _titled_rows(t, row, len(out)):
                nested = {} if declared.groups is None else {"group_heading": row.group or None}
                out.append({**dict(zip(TITLED_FIELDS, said, strict=True)), **nested, **facts})
    fields = [*TITLED_FIELDS, *([] if declared.groups is None else ["group_heading"]), *facts]
    return Document(records=out, table=GuardTable(url or "report", fields, out))


def _declared_layout(
    cfg: PdfTableConfig, content: bytes, uses: Sequence[ExtensionUse], url: str
) -> Document | None:
    """A report read by what the catalog declares of its own layout (cells: titled or lines); None for a table
    found from its borders or grid."""
    if cfg.table.titled is not None:
        return _read_titled(cfg, cfg.table.titled, content, uses, url)
    if cfg.table.lines is not None:
        return _read_lines(cfg, cfg.table.lines, content, uses, url)
    if cfg.table.periods is not None:
        return _read_periods(cfg, cfg.table.periods, content, uses, url)
    return None


def read_document(
    cfg: PdfTableConfig, content: bytes, *, uses: Sequence[ExtensionUse] = (), url: str = ""
) -> Document:
    if (other := _declared_layout(cfg, content, uses, url)) is not None:
        return other
    spec = spec_of(cfg)
    ruled = cfg.table.cells == "ruled"
    geometry = read_pdf(content, max_bytes=cfg.max_pdf_bytes, max_pages=cfg.max_pdf_pages, ruled=ruled)
    rows = (
        parse_ruled(geometry, spec, header_separator=cfg.table.header_separator)
        if ruled
        else parse_tables(geometry, spec)
    )
    group_h, label_h = cfg.table.group_header, cfg.table.label_header
    if not rows:
        headed = " and ".join(repr(h) for h in (group_h, label_h) if h)
        raise LayoutError(f"the report has no table headed {headed}; its layout changed")
    for r in rows:
        cols = [c.column for c in r.cells]
        if len(set(cols)) != len(cols):
            twice = sorted({c for c in cols if cols.count(c) > 1})
            raise LayoutError(
                f"two value columns of the report are both headed {', '.join(repr(c) for c in twice)}; one would "
                "overwrite the other, so the report was not read"
            )
    headers = list(dict.fromkeys(c.column for r in rows for c in r.cells))
    labels = [h for h in (group_h, label_h) if h]
    reserved = {*labels, FAILED_CHECKS} | (set(LONG_FIELDS) if cfg.layout == "long" else set())
    for h in headers:
        if h in reserved:
            raise LayoutError(
                f"a value column is headed {h!r}, like a label column or a field kept for metadata"
            )
    wide: list[dict[str, str | None]] = []
    for row in rows:
        rec: dict[str, str | None] = {group_h: row.group or None} if group_h else {}
        rec[label_h] = row.label
        rec.update({c.column: c.raw for c in row.cells})
        wide.append(rec)
    checks: list[list[tuple[str, str]]] = [[] for _ in rows]
    if cfg.reconcile is not None:
        checks = failed_cells(
            cfg.reconcile,
            [
                Row(
                    r.group,
                    r.label,
                    {c.column: c.value for c in r.cells},
                    grand_total=r.trailing_total,
                    heads_section=group_h is None and r.group == r.label,
                )
                for r in rows
            ],
            headers,
        )
    facts = _facts(uses, geometry, url)
    _no_clash(facts, {k for r in wide for k in r} | reserved | set(LONG_FIELDS))
    out: list[dict[str, str | None]] = []
    for row, rec, found in zip(rows, wide, checks, strict=True):
        if cfg.layout == "wide":
            meta = {FAILED_CHECKS: as_text([s for _c, s in found])} if cfg.reconcile else {}
            out.append({**rec, **facts, **meta})
            continue
        for c in row.cells:
            cell = (
                {FAILED_CHECKS: as_text([s for col, s in found if col == c.column])} if cfg.reconcile else {}
            )
            out.append(
                {**({group_h: rec[group_h]} if group_h else {}), label_h: row.label, LONG_FIELDS[0]: c.column,
                 LONG_FIELDS[1]: c.raw, **facts, **cell}
            )  # fmt: skip
    return Document(records=out, table=GuardTable(url or "report", [*labels, *headers], wide))


def records_of(
    cfg: PdfTableConfig, content: bytes, *, uses: Sequence[ExtensionUse] = (), url: str = ""
) -> list[dict[str, str | None]]:
    return read_document(cfg, content, uses=uses, url=url).records


def _out_of_memory(e: BaseException | None) -> bool:
    """Whether a MemoryError is behind this refusal; the PDF library wraps one in an exception of its own."""
    while e is not None and not isinstance(e, MemoryError):
        inner = e.args[0] if e.args else None
        e = inner if isinstance(inner, BaseException) else e.__cause__ or e.__context__
    return e is not None


def _report_child(job: Job, conn: Any, memory_bytes: int | None) -> None:
    """What isolation.py's killable child runs to parse one report instead of a query: its limits and a CPU limit,
    one report read, one reply (JSON, never pickle). A page with a huge content stream runs inside one PDF library
    call, which read_pdf's own time limit can't stop and nothing there bounds in memory."""
    scrub_environment()
    quiet_output()
    limit_arenas()
    enforced = limit_child(memory_bytes)
    with contextlib.suppress(ImportError, ValueError, OSError):  # Windows has no resource module
        import resource

        cpu = math.ceil(job.timeout_s + KILL_MARGIN_S)  # a backstop: the parent's kill comes first
        resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu + 1))
    cfg, content, uses, url = job.params
    try:
        doc = read_document(cfg, content, uses=uses, url=url)
        reply: tuple[str, Any, Any] = (
            "ok",
            list(doc.table.fields),
            [doc.records, doc.table.name, list(doc.table.rows)],
        )
    except MemoryError:
        reply = ("refused", "too_much_memory", "")
    except LayoutError as e:  # read_pdf makes a LayoutError of whatever the PDF library raised
        code = "too_much_memory" if _out_of_memory(e) else "layout"
        reply = ("refused", code, str(e))
    conn.send_bytes(encode(reply, enforced))
    conn.close()


@functools.cache
def reports() -> Isolation:
    """One per process, so a child that won't die is remembered and no further report is started beside it; the
    hosted server's health and restart look at it too (hosted.CallGuard.poison_reasons)."""
    # A report's reply is small; the operator's query reply limit (HDR_QUERY_REPLY_MB) is not for it.
    return Isolation(child=_report_child, reply_mb=DEFAULT_REPLY_MB)


_REFUSALS = {
    "too_slow": "the PDF took too long to read",
    "busy": "an earlier PDF is still being stopped",
    "too_much_memory": "the PDF needed more memory to read than one report may use",
}


def _read_live(cfg: PdfTableConfig, content: bytes, *, uses: Sequence[ExtensionUse], url: str) -> Document:
    """``read_document`` for a live read, in a child process with a memory limit (HDR_QUERY_MEMORY_MB, enforced on
    Linux), MAX_PARSE_S of CPU and a kill at MAX_PARSE_S or the call's deadline, whichever comes first."""
    job = Job((), params=(cfg, content, tuple(uses), url), timeout_s=MAX_PARSE_S)
    try:
        fields, body = reports().run(job, deadline.remaining())
    except IsolationRefused as e:
        deadline.check()  # the call's own time ran out: its own message
        why = e.message if e.code == "layout" else _REFUSALS.get(e.code, "the PDF could not be read")
        raise PdfLayoutError(why) from e
    records, name, rows = cast(tuple[list[dict[str, str | None]], str, list[dict[str, str | None]]], body)
    return Document(records=records, table=GuardTable(name, fields, rows))


def _reader(live: bool) -> Callable[..., Document]:
    """A stored load parses in this process (ADR 0029: it was saved first); a live read, in a child."""
    return _read_live if live else read_document


def declared_reports(entry: CatalogEntry, cfg: PdfTableConfig) -> list[str]:
    """The reports' own addresses, normalised, in the catalog's order; one outside the source's scope is refused."""
    out = [normalise(u) for u in cfg.reports]
    if outside := [u for u in out if not in_scope(entry.source, u)]:
        raise LayoutError(f"{entry.id}: the report {outside[0]} is outside this source's pages")
    return out


def _report_urls(read: Read, cfg: PdfTableConfig) -> Generator[Page, None, list[str]]:
    """The reports to read, after yielding each page that chose them (kept for provenance)."""
    if cfg.reports:
        return declared_reports(read.entry, cfg)
    if not cfg.item_pages:
        base = read.entry.source.api_url
        index = read.get(base)
        found = documents(read.entry, cfg, index.content, base)
        yield Page(fetch=index, records=[])  # kept for provenance: the page that chose the reports
        return found
    urls: list[str] = []
    declared = item_pages(read.entry, cfg)
    if read.live:  # each report costs its item page and itself: two paced requests
        declared = declared[: clamp_live(cfg.live.max_documents, 2 * LIVE_SECONDS_PER_DOCUMENT)]
    for page in declared:
        item = read.get(page)
        named = item_document(read.entry, cfg, item.content, item.url)
        if named in urls:
            raise LayoutError(
                f"{read.entry.id}: the item pages {declared[urls.index(named)]} and {page} both name the report "
                f"{named}; it would be read twice"
            )
        urls.append(named)
        yield Page(fetch=item, records=[])  # kept for provenance: the page that names the report
    return urls


def pages(read: Read) -> Iterator[Page]:
    cfg: PdfTableConfig = read.config
    urls = yield from _report_urls(read, cfg)
    if read.live:
        ordered = _newest_first(urls) if cfg.live.order_by == "year_in_filename" else urls
        urls = ordered[: clamp_live(cfg.live.max_documents, LIVE_SECONDS_PER_DOCUMENT)]
    left = read.max_rows
    reader = _reader(read.live)
    for url in urls:
        raw = read.get(url)
        doc = reader(cfg, raw.content, uses=read.entry.source.extensions, url=raw.url)
        recs: list[dict[str, Any]] = list(doc.records)
        if left is not None:
            recs, left = recs[: max(0, left)], max(0, left - len(recs))
        yield Page(fetch=raw, records=with_document(recs, raw), tables=(doc.table,))
        if left == 0:
            return


def publisher_fields(entry: CatalogEntry, get: Fetcher) -> set[str]:
    """The fields the newest-listed report gives today, for the contract drift check: its printed labels (or the
    long layout's fields), plus the metadata this type adds to every row."""
    cfg = entry.source.config()
    if not isinstance(cfg, PdfTableConfig):  # registered for pdf_table only
        raise TypeError(f"{entry.id}: read as {entry.source.kind}, not pdf_table")
    if cfg.reports:
        url = declared_reports(entry, cfg)[0]
    elif cfg.item_pages:  # the first declared, as a live read takes them (PdfTableConfig: newest first)
        first = item_pages(entry, cfg)[0]
        url = item_document(entry, cfg, get(first).content, first)
    else:  # the first listed: the newest, on an index that lists newest first
        url = documents(entry, cfg, get(entry.source.api_url).content, entry.source.api_url)[0]
    report = get(url)
    recs = records_of(cfg, report.content, uses=entry.source.extensions, url=report.url)
    return {k for r in recs for k in r} | set(DOCUMENT_FIELDS)
