"""Tableau Server and Tableau Public dashboards: each worksheet's aggregate table, read from bootstrapSession.

A guest view of a Tableau dashboard gets its data in one answer, ``bootstrapSession``: a few chunks, each
``<length>;<json>``. The first lists the dashboard and its worksheets; the second carries the data as a
dictionary of typed value lists (``dataSegments``) and, for each worksheet, which entries of those lists make
up each column (``paneColumnsData``). This module reads those structures and nothing else:

- one table per worksheet, one record per mark, keyed by the worksheet's own field captions, every value as
  the dashboard publishes it. A field that also has display text (an alias) is given twice: ``<caption>`` (the
  value) and ``<caption> (alias)`` (the text shown).
- the dashboard's own suppression is kept as published: an aggregated count shown as "<6" (or "<11", ">=5"
  ...) is never turned into a number. Its value and its display text are both left empty, whatever the value
  field holds, and ``<caption> flag`` holds the marker exactly as shown. A contract that reads such a field must
  also read its flag; a page that would drop the marker is refused.
- a count the chart carries as a number while the dashboard shows it suppressed on the same mark (a tooltip
  reading "<16") is read as suppressed too, where the catalog entry declares which field carries its marker
  (``suppressed_by``). The view also declares the words it writes for a hidden figure (``suppression_words``).
  A marker field may hold a number, one of those words or the "<6" form; anything else stops the read.
- each worksheet's column list is hashed (``layout_hash``) and must equal the hash in the catalog entry, so a
  redesigned dashboard stops the load instead of shifting a column.
- a worksheet whose grain is one person is flagged, and refused on a live read (adapters.guard_page).
- workbook files (.twb, .twbx) are never downloaded. ``<view>.csv`` is not used: on the Detroit Health
  Department's server a dashboard view's .csv answered 404 (checked 2026-11-24); bootstrapSession works everywhere.

The fetcher hands back the captured bootstrapSession for a view URL (crawl.py opens the view in the browser
fetcher and captures the answer whose path contains ``/bootstrapSession/``).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from itertools import product
from typing import Any, Final
from urllib.parse import quote

from health_data_registry.adapters import Fetcher, GuardTable, LayoutError, Page
from health_data_registry.fetch import FetchRefused
from health_data_registry.registry import CatalogEntry, TableauView
from health_data_registry.source_config import compile_pattern

SUPPRESSED: Final = re.compile(r"^\s*(<|>|<=|>=|≤|≥)\s*\d+(\.\d+)?\s*$")
# Tableau names an aggregated field after its aggregation: "SUM(Cases)", "AGG(Count Suppressed)", "CNT(Id)".
# Its own field for several measures on one chart is captioned "Measure Values", with no aggregation in the name
# (its display text and numbered repeats have the usual suffixes). Only these carry counts or figures, so only
# they are read for suppression markers; a dimension label such as the age band "< 20" (or any of "Measure
# Names") is a label, never a suppressed count.
_MEASURE_VALUES: Final = r"Measure Values( #\d+)?( \(alias\))?$"
AGGREGATED: Final = re.compile(rf"^([A-Z]+\(|{_MEASURE_VALUES})")
# The aggregations that make a number of a group (not a date part such as YEAR(...) or MDY(...)), and "Measure
# Values": the fields whose flag the drift check lists as served before any marker has appeared.
COUNTING: Final = re.compile(rf"^((SUM|AGG|CNT|CNTD|COUNT|COUNTD|AVG|MEDIAN|MIN|MAX)\(|{_MEASURE_VALUES})")
NULL_MARKER: Final = "%null%"
# What a marker field holds when its figure is shown: a plain number, with grouping commas or a percent sign.
SHOWN_FIGURE: Final = re.compile(r"\s*-?(?=\.?\d)(\d{1,3}(,\d{3})+|\d+)?(\.\d+)?\s*%?\s*")
ALIAS_SUFFIX: Final = " (alias)"
FLAG_SUFFIX: Final = " flag"
WORKSHEET_FIELD: Final = "worksheet"
VIEW_FIELD: Final = "view"
PERIOD_FIELD: Final = "period"
# The most past values of one filter read one by one: each is a page load on the publisher's host.
MAX_PAST: Final = 24


class TableauLayoutError(LayoutError):
    """The dashboard's answer is not what the catalog entry describes (a redesign, or not a bootstrapSession)."""


@dataclass(frozen=True)
class Column:
    caption: str
    data_type: str
    # (pane index, column index within that pane) for every pane the column appears in
    places: tuple[tuple[int, int], ...]


@dataclass(frozen=True)
class Worksheet:
    name: str
    columns: tuple[Column, ...]
    records: tuple[dict[str, Any], ...]

    @property
    def fields(self) -> list[str]:
        return sorted({k for r in self.records for k in r})

    @property
    def layout_hash(self) -> str:
        return layout_hash(self.columns)

    @property
    def captions(self) -> list[str]:
        return [c.caption for c in self.columns]

    def by_caption(self) -> list[dict[str, Any]]:
        """Each record keyed by caption only (a value, else its display text), for the row-level guard."""
        out = []
        for r in self.records:
            rec = {k.removesuffix(ALIAS_SUFFIX): v for k, v in r.items() if k.endswith(ALIAS_SUFFIX)}
            rec.update({k: v for k, v in r.items() if not k.endswith((ALIAS_SUFFIX, FLAG_SUFFIX))})
            out.append(rec)
        return out


def layout_hash(columns: Sequence[Column]) -> str:
    """sha256 of the worksheet's (caption, data type) pairs in published order: changes when the layout does."""
    text = json.dumps([[c.caption, c.data_type] for c in columns], separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


_CHUNK_LEN = re.compile(r"\s*(\d+);")


def split_chunks(body: bytes | str) -> list[dict[str, Any]]:
    """The JSON chunks of a bootstrapSession answer (``<length>;<json><length>;<json>...``)."""
    try:
        text = body.decode("utf-8") if isinstance(body, bytes) else body
    except UnicodeDecodeError as e:
        raise TableauLayoutError("the bootstrapSession answer is not valid UTF-8") from e
    chunks: list[dict[str, Any]] = []
    i = 0
    while i < len(text):
        m = _CHUNK_LEN.match(text, i)
        if not m:
            raise TableauLayoutError("the answer is not a Tableau bootstrapSession (no <length>; prefix)")
        start = m.end()
        if len(m.group(1)) > 20:
            raise TableauLayoutError("a bootstrapSession chunk length is out of range")
        end = start + int(m.group(1))
        if end > len(text):
            raise TableauLayoutError("the bootstrapSession answer was cut short")
        try:
            chunk = json.loads(text[start:end])
        except json.JSONDecodeError as e:
            raise TableauLayoutError("a bootstrapSession chunk is not valid JSON") from e
        if not isinstance(chunk, dict):
            raise TableauLayoutError("a bootstrapSession chunk is not a JSON object")
        chunks.append(chunk)
        i = end
    if not chunks:
        raise TableauLayoutError("the bootstrapSession answer is empty")
    return chunks


def _get(d: Any, *path: str) -> Any:
    for p in path:
        if not isinstance(d, Mapping) or p not in d:
            return None
        d = d[p]
    return d


def _add_segment_column(full: dict[str, list[Any]], col: Any) -> None:
    if not isinstance(col, Mapping) or "dataType" not in col:
        raise TableauLayoutError("a Tableau dataColumn is missing its dataType")
    vals = col.get("dataValues")
    if vals is not None and not isinstance(vals, list):
        raise TableauLayoutError("a Tableau dataColumn's dataValues is not a list")
    full.setdefault(str(col["dataType"]), []).extend(vals or [])


def _add_segments(full: dict[str, list[Any]], segs: Mapping[str, Any]) -> None:
    try:
        ordered = sorted(segs, key=lambda k: int(k))
    except (ValueError, TypeError) as e:
        raise TableauLayoutError("a Tableau dataSegment key is not an integer") from e
    for key in ordered:
        seg = segs[key]
        if not isinstance(seg, Mapping):
            raise TableauLayoutError("a Tableau dataSegment is not an object")
        for col in seg.get("dataColumns") or []:
            _add_segment_column(full, col)


def _data_dictionary(chunks: Sequence[Mapping[str, Any]]) -> dict[str, list[Any]]:
    """Every data segment's typed value lists, concatenated per data type in segment order."""
    full: dict[str, list[Any]] = {}
    for chunk in chunks:
        for root in (
            _get(chunk, "secondaryInfo", "presModelMap"),
            _get(chunk, "worldUpdate", "applicationPresModel", "presModelMap"),
        ):
            segs = _get(
                root, "dataDictionary", "presModelHolder", "genDataDictionaryPresModel", "dataSegments"
            )
            if isinstance(segs, Mapping):
                _add_segments(full, segs)
    return full


def _viz_models(chunks: Sequence[Mapping[str, Any]]) -> dict[str, Mapping[str, Any]]:
    out: dict[str, Mapping[str, Any]] = {}
    for chunk in chunks:
        for root in (
            _get(chunk, "secondaryInfo", "presModelMap"),
            _get(chunk, "worldUpdate", "applicationPresModel", "presModelMap"),
        ):
            pm = _get(root, "vizData", "presModelHolder", "genPresModelMapPresModel", "presModelMap")
            if not isinstance(pm, Mapping):
                continue
            for name, v in pm.items():
                cd = _get(v, "presModelHolder", "genVizDataPresModel", "paneColumnsData")
                if isinstance(cd, Mapping):
                    out[str(name)] = cd
    return out


def _lookup(full: Mapping[str, list[Any]], data_type: str, index: int, *, alias: bool) -> Any:
    """One value from the dictionary. An index below zero points into the string list (Tableau's encoding): display
    text for an alias, and for a value only the marker Tableau gives a mark that has none, read as empty."""
    if index < 0:
        strings, at = full.get("cstring", []), -index - 1
        if not alias and at < len(strings) and strings[at] == NULL_MARKER:
            return None
        values, index = (strings, at) if alias else ([], index)
    else:
        values = full.get(data_type, [])
    if not 0 <= index < len(values):
        raise TableauLayoutError(f"a {data_type} index ({index}) points outside the data dictionary")
    return values[index]


def _cell(value: Any) -> Any:
    return None if value is None else value


def _parse_column_places(
    name: str, caption: str, c: Mapping[str, Any], n_panes: int
) -> tuple[tuple[int, int], ...]:
    raw_panes = c.get("paneIndices")
    raw_cols = c.get("columnIndices")
    if not isinstance(raw_panes, list) or not isinstance(raw_cols, list) or len(raw_panes) != len(raw_cols):
        raise TableauLayoutError(f"{name}: column {caption} has malformed paneIndices/columnIndices")
    try:
        places = tuple((int(p), int(x)) for p, x in zip(raw_panes, raw_cols, strict=True))
    except (ValueError, TypeError) as e:
        raise TableauLayoutError(f"{name}: column {caption} has a non-integer pane or column index") from e
    if any(not 0 <= pi < n_panes for pi, _ in places):
        raise TableauLayoutError(f"{name}: column {caption} points outside paneColumnsList")
    return places


def read_worksheets(body: bytes | str) -> dict[str, Worksheet]:
    """Every worksheet with data in a bootstrapSession answer, as published (suppression split into flags)."""
    chunks = split_chunks(body)
    full = _data_dictionary(chunks)
    out: dict[str, Worksheet] = {}
    for name, cd in _viz_models(chunks).items():
        panes = cd.get("paneColumnsList") or []
        columns: list[Column] = []
        for c in cd.get("vizDataColumns") or []:
            caption = c.get("fieldCaption")
            if not caption:
                continue  # Tableau's own tuple ids, not a published field
            name_ = str(caption)
            places = _parse_column_places(name, name_, c, len(panes))
            seen = sum(1 for x in columns if x.caption == name_ or x.caption.startswith(name_ + " #"))
            # Two fields can share a caption (the same measure as a count and as a percent): number the repeats
            # in published order so neither overwrites the other.
            columns.append(
                Column(name_ if not seen else f"{name_} #{seen + 1}", str(c.get("dataType")), places)
            )
        records: list[dict[str, Any]] = []
        for p, pane in enumerate(panes):
            viz = pane.get("vizPaneColumns") or []
            here = [(col, idx) for col in columns for (pi, idx) in col.places if pi == p]
            lists: dict[str, list[Any]] = {}
            for col, idx in here:
                if not 0 <= idx < len(viz):
                    raise TableauLayoutError(f"{name}: column {col.caption} points past its pane")
                vals = viz[idx].get("valueIndices") or []
                aliases = viz[idx].get("aliasIndices") or []
                if vals:
                    lists[col.caption] = [_lookup(full, col.data_type, i, alias=False) for i in vals]
                if aliases:
                    lists[col.caption + ALIAS_SUFFIX] = [
                        _lookup(full, col.data_type, i, alias=True) for i in aliases
                    ]
            if not lists:
                continue
            lengths = {len(v) for v in lists.values()}
            if len(lengths) != 1:
                raise TableauLayoutError(f"{name}: the columns of one pane have different lengths; not read")
            n = lengths.pop()
            for i in range(n):
                records.append(_flag_suppressed({k: _cell(v[i]) for k, v in lists.items()}))
        if records:
            out[str(name)] = Worksheet(str(name), tuple(columns), tuple(records))
    return out


def _flag_suppressed(record: dict[str, Any]) -> dict[str, Any]:
    """A cell the dashboard shows as "<6" stays "<6", in a flag field; its own field is left empty, never a number."""
    out = dict(record)
    for k, v in record.items():
        if isinstance(v, str) and AGGREGATED.match(k) and SUPPRESSED.match(v):
            base = k.removesuffix(ALIAS_SUFFIX)
            out[base + FLAG_SUFFIX] = v.strip()
            # Both the value and its display text are emptied, whatever the value field holds: a number behind a
            # "<6" is the count the publisher chose to hide (hard rule 4).
            for field in (base, base + ALIAS_SUFFIX):
                if field in out:
                    out[field] = None
    return out


def _shown_mark(record: Mapping[str, Any], field: str, words: Sequence[str], where: str) -> str | None:
    """The mark a declared marker field shows on this record, or None where it shows a figure or nothing.

    Words are compared trimmed and whatever their case. Any other text stops the read, so a new spelling or a new
    word is reviewed before a figure beside it is read.
    """
    if mark := record.get(field + FLAG_SUFFIX):
        return str(mark)
    known = {w.casefold() for w in words}
    found = None
    for key in (field, field + ALIAS_SUFFIX):
        value = record.get(key)
        text = "" if value is None else str(value).strip()
        if text.casefold() in known:
            found = text
        elif text and text != NULL_MARKER and not SHOWN_FIGURE.fullmatch(text):
            raise TableauLayoutError(
                f"{where}: the field {field} shows {text!r}, which is neither a figure nor a mark the catalog "
                "entry declares; the catalog entry needs review before this dashboard is read"
            )
    return found


def _store_empty(record: dict[str, Any], field: str, mark: str) -> None:
    """Empty a marked field and its display text and flag it; a mark of another chart layer has no such field."""
    keys = [k for k in (field, field + ALIAS_SUFFIX) if k in record]
    for k in keys:
        record[k] = None
    if keys:
        record[field + FLAG_SUFFIX] = mark


def apply_suppressed_by(
    record: Mapping[str, Any],
    suppressed_by: Mapping[str, str],
    words: Sequence[str] = (),
    where: str = "this dashboard",
) -> dict[str, Any]:
    """Store a marked figure empty, with the mark in ``<field> flag``, for each declared marker field.

    A figure is marked where its marker field shows one of the view's declared words or the "<6" form. The marker
    field itself is emptied and flagged the same way.
    """
    out = dict(record)
    for count, marker_field in suppressed_by.items():
        marker = _shown_mark(record, marker_field, words, where)
        if marker is None:
            continue
        for field in (marker_field, count):
            _store_empty(out, field, marker)
    return out


def _check_flags_kept(dataset: str, where: str, record: Mapping[str, Any], wanted: set[str]) -> None:
    """Refuse a record whose suppression marker the contract would drop while it reads the field it flags.

    A count read without its flag would come back empty with no reason, or (if the contract read the other half
    of a value/alias pair) as the number behind the marker; so the page is refused instead, in plain words.
    """
    for k, v in record.items():
        if not k.endswith(FLAG_SUFFIX) or v is None or k in wanted:
            continue
        base = k.removesuffix(FLAG_SUFFIX)
        if base in wanted or base + ALIAS_SUFFIX in wanted:
            raise TableauLayoutError(
                f"{dataset}: {where} now shows {base} as suppressed ({v}), and the contract has no flag column "
                f"for it ({k}); the contract needs review before this dashboard is read"
            )


def _check_declared_captions(dataset: str, view: TableauView, sheets: Mapping[str, Worksheet]) -> None:
    """Refuse a suppressed_by field that no worksheet of the view has: a misspelled or renamed marker field would
    otherwise read as "nothing suppressed" and serve the hidden number (hard rule 4)."""
    captions = {c for name in view.worksheets if name in sheets for c in sheets[name].captions}
    missing = sorted({x for pair in view.suppressed_by.items() for x in pair} - captions)
    if captions and missing:
        raise TableauLayoutError(
            f"{dataset}: no worksheet of view {view.view} has the field {', '.join(missing)}, which the catalog "
            "entry reads suppression from; the catalog entry needs review before this dashboard is read"
        )


def view_url(entry: CatalogEntry, view: str, filters: Mapping[str, str] | None = None) -> str:
    base = entry.source.api_url.rstrip("/")
    # Tableau splits a filter value at each comma into several values, so a value's own comma is escaped.
    picked = "".join(
        f"&{quote(k, safe='()')}={quote(v.replace(chr(92), chr(92) * 2).replace(',', chr(92) + ','), safe='()')}"
        for k, v in (filters or {}).items()
    )
    return f"{base}/{view}?:embed=y&:showVizHome=no{picked}"


def _choices(view: TableauView) -> list[dict[str, str]]:
    """Each set of filter values the view is read with: every combination of the declared values, and one empty
    set for a view with no filter."""
    return [dict(zip(view.filters, values, strict=True)) for values in product(*view.filters.values())]


def _read_view(
    entry: CatalogEntry, fetcher: Fetcher, view: TableauView, chosen: Mapping[str, str]
) -> tuple[Any, dict[str, Worksheet]]:
    """One view's answer and worksheets. A tab that sends nothing is named, so a rename is seen in one run."""
    try:
        raw = fetcher(view_url(entry, view.view, chosen))
    except FetchRefused as e:
        # A missing tab answers 404 or with no data. Any other failure is the server's, not a renamed tab.
        if e.code != "no_data" and e.status != 404:
            raise
        raise FetchRefused(
            e.code,
            f"{entry.publisher}'s dashboard sent no data for the tab {view.view!r}. The tab may have been renamed "
            f"or removed; the catalog entry {entry.id} needs its new address. ({e})",
            status=e.status,
        ) from e
    sheets = read_worksheets(raw.content)
    _check_filters(entry.id, view, chosen, raw.content)
    _check_shows(entry.id, view, chosen, sheets)
    return raw, sheets


def _filter_lists(node: Any) -> Iterator[Mapping[str, Any]]:
    """Every filter the answer describes (``filtersJson``, wherever it sits)."""
    if isinstance(node, Mapping):
        if isinstance(text := node.get("filtersJson"), str):
            try:
                found = json.loads(text)
            except json.JSONDecodeError as e:
                raise TableauLayoutError("the dashboard's filter list is not valid JSON") from e
            yield from (f for f in found if isinstance(f, Mapping))
        for value in node.values():
            yield from _filter_lists(value)
    elif isinstance(node, list):
        for value in node:
            yield from _filter_lists(value)


def _selected(found: Mapping[str, Any]) -> set[str]:
    tuples = _get(found, "table", "tuples") or []
    return {str(t["t"][0]["v"]) for t in tuples if t.get("s")}


def _check_filters(dataset: str, view: TableauView, chosen: Mapping[str, str], body: bytes) -> None:
    """Refuse an answer unless, by the dashboard's own filter list, each filter asked for has that one value
    selected and applies to every worksheet read. An ignored or narrowed filter would otherwise be stored under the
    value asked for."""
    if not chosen:
        return
    filters = list(_filter_lists(split_chunks(body)))
    for name, value in chosen.items():
        picked = [(f, _selected(f)) for f in filters if f.get("fieldCaption") == name]
        applied: set[str] = set()
        for found, selected in picked:
            if selected and selected != {value}:
                raise TableauLayoutError(
                    f"{dataset}: the tab {view.view} was asked for {name} = {value!r} and has "
                    f"{', '.join(sorted(selected))} selected, so nothing was read"
                )
            if selected:
                applied |= set(found.get("targetSheets") or [])
        if missing := sorted(set(view.worksheets) - applied):
            raise TableauLayoutError(
                f"{dataset}: the tab {view.view} has no {name} filter set to {value!r} on {', '.join(missing)}, so "
                "nothing was read; check the view's filters in the catalog entry"
            )


def _check_shows(
    dataset: str, view: TableauView, chosen: Mapping[str, str], sheets: Mapping[str, Worksheet]
) -> None:
    for field, name in view.shows.items():
        wanted = chosen[name]
        found = {
            str(r[field]).strip()
            for ws in sheets.values()
            for r in ws.records
            if r.get(field) not in (None, "", NULL_MARKER)
        }
        if found != {wanted}:
            shown = ", ".join(sorted(found)) or "nothing"
            raise TableauLayoutError(
                f"{dataset}: the tab {view.view} was asked for {wanted!r} and its field {field} shows {shown}, "
                "so nothing was read; check the view's filters in the catalog entry"
            )


def _dashboard_texts(node: Any) -> Iterator[str]:
    """Every text box and chart title the dashboard draws, as plain text."""
    if isinstance(node, Mapping):
        for key in ("dashboardText", "visualTitle"):
            if isinstance(box := node.get(key), Mapping) and isinstance(box.get("caption"), str):
                yield box["caption"]
        for value in node.values():
            yield from _dashboard_texts(value)
    elif isinstance(node, list):
        for value in node:
            yield from _dashboard_texts(value)


def _period_tag(dataset: str, view: TableauView, body: bytes) -> dict[str, str]:
    """The period the dashboard's own title states (``period_text``), read fresh on every load, so a title that
    moves on is what the rows say. No title matching, or two that differ, reads nothing."""
    if view.period_text is None:
        return {}
    pattern = compile_pattern(view.period_text)
    found = {
        m.group(1).strip()
        for text in _dashboard_texts(split_chunks(body))
        if (m := pattern.fullmatch(" ".join(text.split())))
    }
    if len(found) != 1:
        raise TableauLayoutError(
            f"{dataset}: the tab {view.view} has {len(found)} periods matching the catalog entry's period_text, so "
            "nothing was read; check the title on the tab"
        )
    return {PERIOD_FIELD: found.pop()}


def _reported(dataset: str, view: TableauView, body: bytes) -> dict[str, dict[str, str]]:
    """For each worksheet a ``reports`` filter applies to, the value it has selected, from the dashboard's own filter
    list. A filter that applies to none of the view's worksheets, or has not one value selected, reads nothing."""
    out: dict[str, dict[str, str]] = {}
    if not view.reports:
        return out
    filters = list(_filter_lists(split_chunks(body)))
    for name in view.reports:
        picked = [(f, _selected(f)) for f in filters if f.get("fieldCaption") == name]
        chosen = set().union(*(selected for _f, selected in picked)) if picked else set()
        if len(chosen) != 1:
            raise TableauLayoutError(
                f"{dataset}: the tab {view.view} has {len(chosen)} values of {name} selected, so which one its "
                "figures are for isn't known and nothing was read"
            )
        value = chosen.pop()
        applied = {str(s) for found, selected in picked if selected for s in found.get("targetSheets") or []}
        if not applied & set(view.worksheets):
            raise TableauLayoutError(
                f"{dataset}: the filter {name} applies to no worksheet read from the tab {view.view}; the catalog "
                "entry needs review"
            )
        for sheet in applied:
            out.setdefault(sheet, {})[name] = value
    return out


def _picked(dataset: str, view: TableauView, ws_name: str, ws: Worksheet) -> list[dict[str, Any]]:
    """The worksheet's marks the catalog entry reads (all of them unless ``only_marks`` names the worksheet)."""
    rule = view.only_marks.get(ws_name)
    if not rule:
        return list(ws.records)
    kept = [r for r in ws.records if all(f in r if v is None else r.get(f) == v for f, v in rule.items())]
    if not kept:
        raise TableauLayoutError(
            f"{dataset}: the worksheet {ws_name!r} in tab {view.view} no longer has the marks the catalog entry "
            f"reads ({', '.join(rule)}); the catalog entry needs review"
        )
    return kept


def _view_tags(view: TableauView, chosen: Mapping[str, str]) -> dict[str, str]:
    """What the adapter writes on every row of a view: its name, its period where the catalog declares one, and each
    filter value the view was read with."""
    return {VIEW_FIELD: view.view, **({PERIOD_FIELD: view.period} if view.period else {}), **chosen}


def _read_every_time(entry: CatalogEntry) -> list[TableauView]:
    """The views a live read and the drift check open: all but those of past values (each_past), which only a job
    that keeps dated reads opens."""
    spec = entry.source.tableau
    return [v for v in spec.views if v.each_past is None] if spec else []


def _views_of(entry: CatalogEntry, live: bool) -> list[TableauView]:
    """The views one read opens: a live read leaves out those of past values."""
    spec = entry.source.tableau
    if spec is None:  # pragma: no cover - the catalog model requires it for this portal
        raise TableauLayoutError(f"{entry.id}: no tableau views are catalogued")
    return _read_every_time(entry) if live else spec.views


# (tab, filter name) -> the filter's values as the dashboard lists them, and the one the page opened on.
_Choices = dict[tuple[str, str], tuple[list[str], str]]


def _note_choices(
    view: TableauView, body: bytes, reported: Mapping[str, Mapping[str, str]], out: _Choices
) -> None:
    """Keep, for each reported filter, its list of values and the one selected, for the views of its past values."""
    if not view.reports:
        return
    filters = list(_filter_lists(split_chunks(body)))
    current = {name: value for found in reported.values() for name, value in found.items()}
    for name in view.reports:
        listed = [
            str(t["t"][0]["v"])
            for f in filters
            if f.get("fieldCaption") == name
            for t in _get(f, "table", "tuples") or []
        ]
        out[view.view, name] = (list(dict.fromkeys(listed)), current[name])


def _past_choices(entry: CatalogEntry, view: TableauView, choices: _Choices) -> list[dict[str, str]]:
    """Each set of filter values an each_past view is read with: every value the dashboard lists but the one it
    opens on, leaving out the addresses the stored reads already fetched."""
    spec = entry.source.tableau
    held = spec.held if spec else frozenset()
    name = str(view.each_past)
    if (view.view, name) not in choices:
        raise TableauLayoutError(f"{entry.id}: the tab {view.view} gave no list of values of {name}")
    listed, current = choices[view.view, name]
    if len(listed) > MAX_PAST:
        raise TableauLayoutError(
            f"{entry.id}: the filter {name} on the tab {view.view} lists {len(listed)} values, more than the "
            f"{MAX_PAST} read one by one, so nothing was read"
        )
    out = [{**chosen, name: value} for chosen in _choices(view) for value in listed if value != current]
    return [c for c in out if view_url(entry, view.view, c) not in held]


def _each_load(
    entry: CatalogEntry, views: Sequence[TableauView], choices: _Choices
) -> Iterator[tuple[TableauView, dict[str, str]]]:
    """Each page load of a read, in the catalog's order. A past value's loads are worked out when they are reached,
    from the list an earlier view of the tab gave."""
    for view in views:
        for chosen in _choices(view) if view.each_past is None else _past_choices(entry, view, choices):
            yield view, chosen


def _sheet_rows(
    entry: CatalogEntry,
    view: TableauView,
    sheets: Mapping[str, Worksheet],
    tags: Mapping[str, str],
    reported: Mapping[str, Mapping[str, str]],
    wanted: set[str] | None,
) -> tuple[list[dict[str, Any]], dict[str, str], list[GuardTable]]:
    """One load's records, the layout hash of each worksheet read, and the tables the row guard reads."""
    recs: list[dict[str, Any]] = []
    layout: dict[str, str] = {}
    tables: list[GuardTable] = []
    # A past value the dashboard draws no chart at all for has no rows; one chart missing is a redesign.
    none_sent = view.each_past is not None and not set(view.worksheets) & set(sheets)
    for ws_name, expected in () if none_sent else view.worksheets.items():
        ws = sheets.get(ws_name)
        if ws is None:
            raise TableauLayoutError(
                f"{entry.id}: the dashboard view {view.view} no longer has the worksheet {ws_name!r}; "
                "the catalog entry needs review"
            )
        if ws.layout_hash != expected:
            raise TableauLayoutError(
                f"{entry.id}: the worksheet {ws_name!r} in view {view.view} was redesigned (its columns are "
                f"now {', '.join(c.caption for c in ws.columns)}); the contract needs review before it is read"
            )
        # The row guard reads each worksheet by its captions: adapters.guard_page, on the tables below.
        tables.append(GuardTable(f"{view.view}/{ws_name}", ws.captions, ws.by_caption()))
        layout[f"{view.view}/{ws_name}"] = ws.layout_hash
        for r in _picked(entry.id, view, ws_name, ws):
            rec = {
                **tags,
                **reported.get(ws_name, {}),
                WORKSHEET_FIELD: ws_name,
                **apply_suppressed_by(
                    r, view.suppressed_by, view.suppression_words, f"{entry.id}: {view.view}/{ws_name}"
                ),
            }
            if wanted is not None:
                _check_flags_kept(entry.id, f"{view.view}/{ws_name}", rec, wanted)
                rec = {k: v for k, v in rec.items() if k in wanted}
            recs.append(rec)
    return recs, layout, tables


def pages(
    entry: CatalogEntry,
    fetcher: Fetcher,
    *,
    max_rows: int | None = None,
    fields: list[str] | None = None,
    live: bool = False,
) -> Iterator[Page]:
    """One page per catalogued view: the declared worksheets' records, each tagged with view and worksheet
    (and with the period, where the catalog declares the view's)."""
    left = max_rows
    wanted = set(fields) if fields else None
    choices: _Choices = {}
    for view, chosen in _each_load(entry, _views_of(entry, live), choices):
        raw, sheets = _read_view(entry, fetcher, view, chosen)
        _check_declared_captions(entry.id, view, sheets)
        period = _period_tag(entry.id, view, raw.content)
        reported = _reported(entry.id, view, raw.content)
        _note_choices(view, raw.content, reported, choices)
        tags = {**_view_tags(view, chosen), **period}
        recs, layout, tables = _sheet_rows(entry, view, sheets, tags, reported, wanted)
        if left is not None:
            recs, left = recs[: max(0, left)], max(0, left - len(recs))
        yield Page(fetch=raw, records=recs, layout=layout, tables=tuple(tables))
        if left == 0:
            break  # the row limit is used up: no more views are opened


def publisher_fields(entry: CatalogEntry, fetcher: Fetcher) -> set[str]:
    """Every field the catalogued worksheets serve today, for the contract drift check.

    An aggregated field's ``<caption> flag`` is served too: the adapter writes it whenever the dashboard shows that
    field suppressed, so a contract may read it before any marker has appeared.
    """
    out = {VIEW_FIELD, WORKSHEET_FIELD}
    for view in _read_every_time(entry):
        _raw, sheets = _read_view(entry, fetcher, view, _choices(view)[0])
        for ws_name in view.worksheets:
            if ws_name in sheets:
                out |= set(sheets[ws_name].fields)
                out |= {c.caption + FLAG_SUFFIX for c in sheets[ws_name].columns if COUNTING.match(c.caption)}
        out |= {f + FLAG_SUFFIX for pair in view.suppressed_by.items() for f in pair}
        out |= set(_view_tags(view, _choices(view)[0])) | set(view.reports)
        out |= {PERIOD_FIELD} if view.period_text is not None else set()
    return out
