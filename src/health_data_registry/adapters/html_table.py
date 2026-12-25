"""html_table adapter type: tables on server-rendered HTML pages, or a listing of item pages.

Shape ``table``: the one ``<table>`` the selector names on the page at ``api_url`` (an optional caption must match
exactly). The type makes one request per call; a redirect is followed, as a request of its own, only to a page
inside the source's own scope (at most ``MAX_HOPS``). Header cells give the field names, every body cell is a record value as printed (footnote markers
kept). With ``row_field`` set, each body row also carries its 1-based position in the table (metadata). A header cell spanning columns or rows is joined top-down with ``header_separator`` when the catalog
declares one, else refused; a body cell that spans is refused. Nested tables are not read into their parent.

Shape ``listing``: a paginated search listing and one page per item, crawled by the resumable runner in
listing.py; this module reads one listing page (its item links and its own total) and one item page (its fields,
by selector, or a ``parse`` extension). Every record carries the provenance of the page it was read from
(``document_url``, ``document_sha256``, ``document_retrieved_at``).

Shape ``table`` over several pages (``pages``): the same table on every page a URL template names, filled from
declared, bounded parameter sets; each row carries the values of its page's parameters (metadata). A read may be
scoped to some of the declared values (``Read.scope``: a clinician's places and years, say), never to a value the
catalog doesn't list. With ``place_field``, a page naming another place than the catalog lists for its values is
refused before any of its rows is handed on. A live read is refused before its first page when it needs more pages than the catalog's
``live_max_pages`` or the hosted call's deadline allows at the host's pace, so it is never cut short.

Section rows (``section_rows``): a body row whose one non-blank cell spans the rest of the table labels the rows
under it ("Number of Gonorrhea Cases"); its text, matched whole against the declared pattern, is kept on each of
them. Any other spanning body cell is still refused.

Every field the page has is handed on, not only the ones the contract reads (hard rule 15: the raw layer keeps what
the publisher sent; staging reads the contract's fields). Cell text is the text a browser shows: runs of
whitespace collapse to one space (html.Element.text); nothing else about a value is changed.
"""

from __future__ import annotations

import itertools
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Any, Final
from urllib.parse import quote, unquote, urlsplit

from health_data_registry.access import ScopeRefused, normalise, redact_url
from health_data_registry.adapters import (
    DOCUMENT_FIELDS,
    Fetcher,
    LayoutError,
    Page,
    Read,
    parse_page,
    with_document,
)
from health_data_registry.adapters.errors import LiveReadTooLarge, PageScopeRefused
from health_data_registry.adapters.extensions import ExtensionRefused, resolved
from health_data_registry.adapters.html import Element, select
from health_data_registry.fetch import FetchRefused
from health_data_registry.registry import CatalogEntry
from health_data_registry.source_config import HtmlTableConfig, ListingConfig, PageTemplate, match_whole
from health_data_registry.store import RawFetch

MAX_SPAN = 100
MAX_HOPS = 3  # redirects followed for one table page, each a request of its own and each checked for scope


def get_following(entry: CatalogEntry, get: Fetcher, url: str, max_hops: int = MAX_HOPS) -> RawFetch:
    """``url``, following up to ``max_hops`` redirects, each only into the source's own scope (the scoped getter
    checks each hop). A live templated read follows none: its page budget counts one request a page."""
    for _hop in range(max_hops + 1):
        try:
            return get(url)
        except FetchRefused as e:
            if e.code != "too_many_redirects" or e.location is None:
                raise
            url = e.location
        except ScopeRefused as e:
            raise LayoutError(
                f"{entry.id}: the page redirects to {redact_url(url)}, outside this source's pages"
            ) from e
    if max_hops == 0:
        raise LayoutError(f"{entry.id}: the page redirects, and a live read of a templated page follows none")
    raise LayoutError(f"{entry.id}: the page redirected more than {max_hops} times")


def _closest_table(el: Element) -> Element | None:
    p = el.parent
    while p is not None and p.tag != "table":
        p = p.parent
    return p


def _rows(table: Element) -> list[Element]:
    return [tr for tr in table.iter() if tr.tag == "tr" and _closest_table(tr) is table]


def _cells(tr: Element) -> list[Element]:
    return [c for c in tr.children if isinstance(c, Element) and c.tag in ("td", "th")]


def _span(cell: Element, name: str) -> int:
    try:
        n = int(cell.attrs.get(name, "1") or "1")
    except ValueError as e:
        raise LayoutError(f"a table cell has a {name} that is not a number") from e
    if not 1 <= n <= MAX_SPAN:
        raise LayoutError(f"a table cell has a {name} of {n}")
    return n


def _next_free(slots: dict[tuple[int, int], str], r: int, c: int) -> int:
    """The first column from ``c`` on that no spanning cell above has taken in row ``r``."""
    while (r, c) in slots:
        c += 1
    return c


def _place_row(slots: dict[tuple[int, int], str], r: int, tr: Element) -> bool:
    """Put one header row's cells into every slot each covers; True when any of them spans."""
    spans = False
    c = 0
    for cell in _cells(tr):
        c = _next_free(slots, r, c)
        cs, rs = _span(cell, "colspan"), _span(cell, "rowspan")
        spans = spans or cs > 1 or rs > 1
        slots.update({(r + dr, c + dc): cell.text() for dr in range(rs) for dc in range(cs)})
        c += cs
    return spans


def _column_label(slots: dict[tuple[int, int], str], c: int, nrows: int, separator: str) -> str:
    """One column's label: its distinct texts down the header rows, joined with ``separator``."""
    texts = filter(None, (slots.get((r, c), "") for r in range(nrows)))
    return separator.join(text for text, _same in itertools.groupby(texts))


def _header(entry: CatalogEntry, cfg: HtmlTableConfig, rows: list[Element]) -> list[str]:
    slots: dict[tuple[int, int], str] = {}
    spans = False
    for r, tr in enumerate(rows):
        spans = _place_row(slots, r, tr) or spans
    if spans and cfg.header_separator is None:
        raise LayoutError(f"{entry.id}: the table's header has cells spanning columns or rows, and the catalog "
                          "declares no header_separator to join them")  # fmt: skip
    width = 1 + max((c for _r, c in slots), default=-1)
    labels = [_column_label(slots, c, len(rows), cfg.header_separator or "") for c in range(width)]
    if any(not label for label in labels) or len(set(labels)) != len(labels):
        raise LayoutError(f"{entry.id}: the table's header has an empty or repeated label")
    return labels


def read_table(
    entry: CatalogEntry, cfg: HtmlTableConfig, content: bytes, values: Mapping[str, str] | None = None
) -> tuple[list[str], list[dict[str, str]]]:
    """The labels and records of the one table the config names. With a templated page's parameter ``values``,
    the page is first checked to be the place the catalog lists for them."""
    if cfg.table_selector is None:  # the config model requires one for shape table
        raise ValueError(f"{entry.id}: an html_table table needs a table_selector")
    doc = parse_page(content)
    found = [t for t in select(doc, cfg.table_selector) if t.tag == "table"]
    if len(found) != 1:
        raise LayoutError(
            f"{entry.id}: the page has {len(found)} tables matching {cfg.table_selector!r}, not one"
        )
    table = found[0]
    if cfg.caption is not None:
        caps = [c.text() for c in table.children if isinstance(c, Element) and c.tag == "caption"]
        if caps != [cfg.caption]:
            raise LayoutError(
                f"{entry.id}: the table's caption is {caps[0] if caps else 'missing'!r}, not {cfg.caption!r}"
            )
    page = _page_values(entry, cfg, doc)
    _check_place(entry, cfg, values, page)
    rows = _rows(table)
    head = [tr for tr in rows if tr.parent is not None and tr.parent.tag == "thead"] or rows[:1]
    labels = _header(entry, cfg, head)
    # Compared ignoring case: DuckDB reads identifiers so, and 'Table_Row' beside 'table_row' would collide late.
    folded = {lbl.casefold() for lbl in labels}
    for name in cfg.added_fields():
        if name.casefold() in folded:
            raise LayoutError(
                f"{entry.id}: the table has a column named {name}, a field the catalog adds to every row "
                "(its row_field, a page parameter, a page field or its section field)"
            )
    sections = cfg.section_rows
    section: str | None = None
    records: list[dict[str, str]] = []
    position = 0  # the row's place among the table's body rows, section rows included
    for tr in rows:
        if tr in head:
            continue
        position += 1
        cells = _cells(tr)
        if sections is not None and (label := _section_label(cells, len(labels))) is not None:
            if match_whole(sections.pattern, label) is None:
                raise LayoutError(
                    f"{entry.id}: a row of the table labels the rows under it {label!r}, which is not a section "
                    "the catalog describes"
                )
            section = label
            continue
        if any(_span(c, "colspan") > 1 or _span(c, "rowspan") > 1 for c in cells):
            raise LayoutError(f"{entry.id}: a body row of the table has a cell spanning columns or rows")
        if len(cells) != len(labels):
            raise LayoutError(f"{entry.id}: a body row has {len(cells)} cells for {len(labels)} columns")
        rec = {label: cell.text() for label, cell in zip(labels, cells, strict=True)}
        if cfg.row_field is not None:
            rec[cfg.row_field] = str(position)
        if sections is not None:
            if section is None:
                raise LayoutError(f"{entry.id}: a body row of the table comes before the first section row")
            rec[sections.field] = section
        records.append({**rec, **page})
    return labels, records


def _page_values(entry: CatalogEntry, cfg: HtmlTableConfig, doc: Element) -> dict[str, str]:
    """Each declared page field's text: the one element its selector matches on the page (none or two refused), or
    the part of it the field's pattern keeps."""
    out = {}
    for name, field in (cfg.page_fields or {}).items():
        hits = select(doc, field.selector)
        if len(hits) != 1:
            raise LayoutError(
                f"{entry.id}: the page has {len(hits)} elements for {name} ({field.selector!r}), not one"
            )
        text = hits[0].text()
        if field.pattern is not None:
            m = match_whole(field.pattern, text)
            if m is None:
                raise LayoutError(
                    f"{entry.id}: the page's {name} reads {text[:200]!r}, not as the catalog describes"
                )
            kept = m.group(1)
            if kept is None or not kept.strip():
                # An optional or empty group would put no value on every row of the page; refuse instead.
                raise LayoutError(
                    f"{entry.id}: the page's {name} reads {text[:200]!r}, and the part the catalog keeps is empty"
                )
            text = kept
        out[name] = text
    return out


def _check_place(
    entry: CatalogEntry, cfg: HtmlTableConfig, values: Mapping[str, str] | None, page: Mapping[str, str]
) -> None:
    """With ``place_field``, the page prints the place the catalog lists for the values it was asked for."""
    pset = None if cfg.pages is None else cfg.pages.place_set()
    if values is None or pset is None or pset.places is None or pset.place_field is None:
        return
    asked = [values[f] for f in pset.fields]
    listed = pset.places[pset.values.index(asked)]
    printed = page[pset.place_field]
    if printed != listed:
        codes = ", ".join(f"{f} {values[f]}" for f in pset.fields)
        raise LayoutError(
            f"{entry.id}: the publisher's page for {codes} names {printed[:200]!r}, and the catalog lists "
            f"{listed!r} there, so the publisher's page codes have moved and nothing from this page was used. It "
            "is read again once a maintainer corrects the catalog's list."
        )


def _section_label(cells: list[Element], width: int) -> str | None:
    """The text of a section row (one non-blank cell spanning columns, the row exactly as wide as the table, no
    cell spanning rows), or None for any other row."""
    if any(_span(c, "rowspan") > 1 for c in cells) or sum(_span(c, "colspan") for c in cells) != width:
        return None
    filled = [c for c in cells if c.text()]
    if len(filled) != 1 or _span(filled[0], "colspan") < 2:
        return None
    return filled[0].text()


def template_pages(
    entry: CatalogEntry, tpl: PageTemplate, scope: Mapping[str, frozenset[str]] | None = None
) -> list[tuple[str, dict[str, str]]]:
    """Each page the template names, as (URL, its parameter values), in the catalog's order; with ``scope``, only
    the pages whose values are all among those asked for. A scope naming a field the template doesn't declare,
    naming some but not all of one set's fields (a place's code without its type), naming no field at all, or
    asking for a value no set lists, is refused: a read never reaches a page the catalog doesn't name, and only
    ``scope=None`` reads every page."""
    sets = [[dict(zip(p.fields, row, strict=True)) for row in p.values] for p in tpl.parameters]
    if scope is not None:
        named = set(scope)
        if not named or named - set(tpl.fields()):
            raise PageScopeRefused("This source's pages can't be chosen that way, so nothing was read.")
        if any(named & set(p.fields) and not set(p.fields) <= named for p in tpl.parameters):
            raise PageScopeRefused(
                "This source's pages are chosen by a whole place (its kind and its code together), so nothing "
                "was read."
            )
        for name, wanted in scope.items():
            if not isinstance(wanted, set | frozenset):
                # A str would be read as its characters ('82' as {'8', '2'}) and reach pages no one asked for.
                raise TypeError(f"the scope for {name} is a set of values, not {type(wanted).__name__}")
            listed = {v[name] for s in sets for v in s if name in v}
            missing = sorted(set(wanted) - listed)
            if missing:
                raise PageScopeRefused(
                    f"This source has no page for {', '.join(repr(m) for m in missing)}; the catalog lists every "
                    "page it reads, so nothing was read."
                )
        sets = [[v for v in s if all(v[k] in scope[k] for k in v if k in scope)] for s in sets]
    out = []
    for combo in itertools.product(*sets):
        values = {k: v for part in combo for k, v in part.items()}
        encoded = {k: quote(v, safe="") for k, v in values.items()}
        out.append((tpl.url_template.format(host=entry.source.host, **encoded), values))
    return out


def live_budget(read: Read, needed: int) -> tuple[int, float]:
    """How many templated pages a live read may fetch, and the seconds budgeted for each: the catalog's
    live_max_pages, cut to what the hosted call's deadline leaves time for at the host's pace plus the catalog's
    live_seconds_per_page. Unlike access.clamp_live there is no floor of one page: with less than one page's time
    left the answer is 0, so the read is refused before its first page rather than cut short.

    The host's robots.txt is read first, through the getter's access policy (``Read.read_robots``), so its
    Crawl-delay or Request-rate is in the pace before any page is budgeted; that request is the access policy's
    own, and the deadline's time left is taken after it. A robots.txt that can't be read now is asked for again
    before every page (crawl.Robots), so each page is budgeted that request's time too. The source's own
    min_interval_s can only slow the pace (access.pace_s)."""
    import time

    from health_data_registry import deadline
    from health_data_registry.access import pace_scale
    from health_data_registry.crawl import MIN_INTERVAL_S

    cfg: HtmlTableConfig = read.config
    if cfg.pages is None:  # only called for a templated source
        raise ValueError(f"{read.entry.id} has no page template")
    host = read.entry.source.host
    robots_s = 0.0
    # A read over the catalog's page limit can't go ahead whatever robots.txt says, so it sends nothing.
    if read.read_robots is not None and needed <= cfg.pages.live_max_pages:
        started = time.monotonic()
        if not read.read_robots(host):
            robots_s = max(0.0, time.monotonic() - started)
    policy = read.pace_for(host) if read.pace_for is not None else MIN_INTERVAL_S
    # pace_for is already scaled by HDR_PACE_SCALE; only the source's own interval still needs it.
    pace = max(policy, (read.entry.source.min_interval_s or 0.0) * pace_scale())
    per_page = robots_s + pace + cfg.pages.live_seconds_per_page
    allowed = min(cfg.pages.live_max_pages, needed)
    left = deadline.remaining()
    if left is not None:
        allowed = min(allowed, max(0, int(left // per_page)))
    return allowed, per_page


def pages(read: Read) -> Iterator[Page]:
    cfg: HtmlTableConfig = read.config
    if cfg.shape == "listing":
        if read.scope is not None:
            raise PageScopeRefused(
                "This source is read whole: its pages can't be chosen by place, condition or year."
            )
        from health_data_registry.listing import crawl_pages

        yield from crawl_pages(read)
        return
    if cfg.pages is None:
        if read.scope is not None:
            raise PageScopeRefused(
                "This source is one page, read whole: it can't be chosen by place, condition or year."
            )
        raw = get_following(read.entry, read.get, read.entry.source.api_url)
        _labels, recs = read_table(read.entry, cfg, raw.content)
        if read.max_rows is not None:
            recs = recs[: max(0, read.max_rows)]
        yield Page(fetch=raw, records=with_document(recs, raw))
        return
    todo = template_pages(read.entry, cfg.pages, read.scope)
    if not todo:
        raise PageScopeRefused(
            "This source has no page for everything asked for together, so nothing was read."
        )
    if read.live:
        allowed, per_page = live_budget(read, len(todo))
        if len(todo) > allowed:
            raise LiveReadTooLarge(len(todo), allowed, per_page)  # before any request: never cut short
    hops = 0 if read.live else MAX_HOPS
    left = read.max_rows
    first: list[str] | None = None
    for url, values in todo:
        raw = get_following(read.entry, read.get, url, hops)
        labels, recs = read_table(read.entry, cfg, raw.content, values)
        if first is None:
            first = labels
        elif labels != first:  # every page is the same table: a column renamed on one page is a layout change
            raise LayoutError(
                f"{read.entry.id}: the page {redact_url(url)} has columns {labels}, not the {first} of the first page"
            )
        if left is not None:
            recs, left = recs[: max(0, left)], max(0, left - len(recs))
        yield Page(fetch=raw, records=with_document([{**r, **values} for r in recs], raw))
        if left == 0:
            return


def publisher_fields(entry: CatalogEntry, get: Fetcher) -> set[str]:
    cfg = entry.source.config()
    if not isinstance(cfg, HtmlTableConfig):  # registered for html_table only
        raise TypeError(f"{entry.id}: read as {entry.source.kind}, not html_table")
    if cfg.listing is not None:
        return set(cfg.listing.fields) | set(DOCUMENT_FIELDS)
    url, values = (entry.source.api_url, None) if cfg.pages is None else template_pages(entry, cfg.pages)[0]
    labels, _recs = read_table(entry, cfg, get_following(entry, get, url).content, values)
    return set(labels) | set(DOCUMENT_FIELDS) | set(cfg.added_fields())


# ------------------------------------------------------------------------------------------------- listing

# The record field that names what couldn't be read from a saved item page (absent when everything was).
PARSE_PROBLEMS: Final = "parse_problems"


class NotAnItemPage(LayoutError):
    """A reply that isn't the publisher's item page: the crawl stops."""


@dataclass(frozen=True)
class ListingItem:
    """One item link on a listing page: its normalised URL, the link's text and the year its path names."""

    url: str
    text: str
    year: int | None = None


def listing_page(
    entry: CatalogEntry, cfg: ListingConfig, content: bytes, url: str
) -> tuple[int, list[ListingItem]]:
    """A listing page's own total and its item links (absolute, normalised), each one checked whole against the
    item path pattern. A total that can't be read, or a link outside the pattern, is refused."""
    doc = parse_page(content)
    counts = [el.text() for el in select(doc, cfg.results_count_selector)]
    totals = [m for t in counts if (m := match_whole(cfg.results_count_pattern, t)) is not None]
    if len(totals) != 1:
        raise LayoutError(f"{entry.id}: the listing at {url} does not show its number of results")
    total = int(totals[0].group(1).replace(",", ""))
    items: list[ListingItem] = []
    for a in select(doc, cfg.item_link_selector):
        try:
            link = normalise(a.attrs.get("href", ""), url)
        except ScopeRefused as e:
            raise LayoutError(f"{entry.id}: the listing at {url} links an item it can't read ({e})") from e
        m = match_whole(cfg.item_path_pattern, unquote(urlsplit(link).path))
        if m is None:
            raise LayoutError(f"{entry.id}: the listing at {url} links {link}, which is not an item page")
        named = m.group(cfg.item_year_group) if cfg.item_year_group is not None else None
        year = int(named) if named is not None else None  # an item whose address carries no year
        if link not in [i.url for i in items]:
            items.append(ListingItem(link, a.text(), year))
    return total, items


def check_access(entry: CatalogEntry, cfg: ListingConfig, content: bytes, url: str) -> None:
    """The one check a saved item page passes before it is counted as read: is it the publisher's item page at all?
    A challenge or error page served as if it were fine stops the crawl (access, not format). With ``page_selector``
    the page holds that element; without one it holds at least one declared field. How its facts are printed is
    never judged here (item_records does that, from the saved bytes)."""
    doc = parse_page(content)
    wanted = [cfg.page_selector] if cfg.page_selector is not None else list(cfg.fields.values())
    if not any(select(doc, selector) for selector in wanted):
        raise NotAnItemPage(
            f"{entry.id}: {url} is not one of the publisher's item pages (a challenge or error page, or the site "
            "was redesigned); it has none of what the catalog says every item page holds"
        )


def _read_number(cfg: ListingConfig, rec: dict[str, Any], listed_text: str | None,
                 problems: list[str]) -> None:  # fmt: skip
    """The item's number and, from a numbered heading, its title. Nothing is refused: what doesn't parse is left
    empty and named in ``problems``. A heading that doesn't start with the page's own number is the whole title,
    so no leading word is ever cut off it; one that starts with another number is also named."""
    rule = cfg.item_number
    if rule is None:
        return
    printed = rec.get(rule.field)
    found = None if printed is None else match_whole(rule.field_pattern, str(printed).strip())
    number = None if found is None else found.group(1)
    if number is None:
        problems.append(f"{rule.field}: missing or not a number")

    def other(shown: str) -> bool:
        return number is not None and shown != number and match_whole(rule.number_like, shown) is not None

    listed = None if listed_text is None else match_whole(rule.link_text_pattern, listed_text.strip())
    if listed is not None and other(listed.group(1)):
        problems.append(f"{rule.field}: the listing numbers this page differently")
    head = rule.heading
    if head is None:
        return
    text = rec.get(head.field)
    if not text:
        rec[head.title] = None
        problems.append(f"{head.title}: the page has no heading")
        return
    split = match_whole(head.pattern, text)
    rec[head.title] = split.group(2) if split is not None and split.group(1) == number else text
    if split is not None and other(split.group(1)):
        problems.append(f"{head.title}: the heading starts with a number that isn't the page's {rule.field}")


def item_records(entry: CatalogEntry, cfg: ListingConfig, content: bytes, url: str,
                 listed_text: str | None = None) -> list[dict[str, Any]]:  # fmt: skip
    """One saved item page's record: the declared fields' text, then each ``parse`` extension's fields, in the
    catalog's order, then its number and title (``item_number``). It runs on the kept bytes, after the crawl, so a
    fix here reads the saved pages again and needs no new request. A page is never refused for how it prints a
    fact: what can't be read is left empty and named in ``parse_problems``, which the contract's quality rule
    counts. Two extensions that read one field are the catalog's error, and refused."""
    doc = parse_page(content)
    rec: dict[str, Any] = {}
    problems: list[str] = []
    for name, selector in cfg.fields.items():
        hits = select(doc, selector)
        if len(hits) > 1:
            problems.append(f"{name}: {len(hits)} elements on the page, not one")
        rec[name] = hits[0].text() if len(hits) == 1 else None
    for ext, args in resolved(entry.source.extensions, "parse"):
        try:
            got = [dict(r) for r in ext.run(args, content, url)]
        except (LayoutError, ExtensionRefused) as e:
            problems.append(f"{ext.name}: {str(e).replace(url, 'the page')}")
            continue
        if len(got) != 1:
            problems.append(f"{ext.name}: read {len(got)} records, not one")
            continue
        twice = sorted(set(got[0]) & set(rec))
        if twice:
            raise LayoutError(
                f"{entry.id}: extension {ext.name} reads {', '.join(twice)}, which is already read"
            )
        rec.update(got[0])
    problems += [f"{name}: nothing read on the page" for name in cfg.expected if not rec.get(name)]
    _read_number(cfg, rec, listed_text, problems)
    if problems:
        rec[PARSE_PROBLEMS] = "; ".join(problems)
    return [rec]
