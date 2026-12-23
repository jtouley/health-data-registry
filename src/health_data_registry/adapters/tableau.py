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
  (``suppressed_by``).
- each worksheet's column list is hashed (``layout_hash``) and must equal the hash in the catalog entry, so a
  redesigned dashboard stops the load instead of shifting a column.
- a worksheet whose grain is one person is refused (adapters/row_guard.py).
- workbook files (.twb, .twbx) are never downloaded. ``<view>.csv`` is not used: on the Detroit Health
  Department's server a dashboard view's .csv answered 404 (checked 2026-11-24); bootstrapSession works everywhere.

The fetcher hands back the captured bootstrapSession for a view URL (crawl.py opens the view in the browser
fetcher and captures the answer whose path contains ``/bootstrapSession/``). A view whose catalog names a
``walk_filter`` is kept open after that load: each value of the filter is chosen, Tableau's
``/commands/tabdoc/`` answers are read the same way, and the load fails if a listed place is missing or the
page and the answer disagree.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from health_data_registry.adapters import Fetcher, GuardTable, LayoutError, Page
from health_data_registry.adapters.row_guard import check_grain
from health_data_registry.registry import CatalogEntry, TableauView

SUPPRESSED: Final = re.compile(r"^\s*(<|>|<=|>=|≤|≥)\s*\d+(\.\d+)?\s*$")
# Tableau names an aggregated field after its aggregation: "SUM(Cases)", "AGG(Count Suppressed)", "CNT(Id)".
# Only those carry counts, so only they are read for suppression markers; a dimension label such as the age
# band "< 20" is a label, never a suppressed count.
AGGREGATED: Final = re.compile(r"^[A-Z]+\(")
# The aggregations that make a number of a group (not a date part such as YEAR(...) or MDY(...)): the fields whose
# flag the drift check lists as served before any marker has appeared.
COUNTING: Final = re.compile(r"^(SUM|AGG|CNT|CNTD|COUNT|COUNTD|AVG|MEDIAN|MIN|MAX)\(")
NULL_MARKER: Final = "%null%"
ALIAS_SUFFIX: Final = " (alias)"
FLAG_SUFFIX: Final = " flag"
WORKSHEET_FIELD: Final = "worksheet"
VIEW_FIELD: Final = "view"
FILTER_FIELD: Final = "filter_value"
PERIOD_FIELD: Final = "period"
# How many walked places are compared with the page: the first, one in the middle, and the last.
COMPARE_PLACES: Final = 3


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


def _columns_of(name: str, cd: Mapping[str, Any]) -> list[Column]:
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
        columns.append(Column(name_ if not seen else f"{name_} #{seen + 1}", str(c.get("dataType")), places))
    return columns


def _column_lists(
    name: str,
    viz: Sequence[Any],
    here: Sequence[tuple[Column, int]],
    full: Mapping[str, list[Any]],
) -> dict[str, list[Any]]:
    lists: dict[str, list[Any]] = {}
    for col, idx in here:
        if not 0 <= idx < len(viz):
            raise TableauLayoutError(f"{name}: column {col.caption} points past its pane")
        vals = viz[idx].get("valueIndices") or []
        aliases = viz[idx].get("aliasIndices") or []
        if vals:
            lists[col.caption] = [_lookup(full, col.data_type, i, alias=False) for i in vals]
        if aliases:
            lists[col.caption + ALIAS_SUFFIX] = [_lookup(full, col.data_type, i, alias=True) for i in aliases]
    return lists


def _pane_records(name: str, lists: Mapping[str, list[Any]]) -> list[dict[str, Any]]:
    if not lists:
        return []
    lengths = {len(v) for v in lists.values()}
    if len(lengths) != 1:
        raise TableauLayoutError(f"{name}: the columns of one pane have different lengths; not read")
    n = lengths.pop()
    return [_flag_suppressed({k: _cell(v[i]) for k, v in lists.items()}) for i in range(n)]


def _records_of(
    name: str, cd: Mapping[str, Any], columns: Sequence[Column], full: Mapping[str, list[Any]]
) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for p, pane in enumerate(cd.get("paneColumnsList") or []):
        viz = pane.get("vizPaneColumns") or []
        here = [(col, idx) for col in columns for (pi, idx) in col.places if pi == p]
        records.extend(_pane_records(name, _column_lists(name, viz, here, full)))
    return records


def _sheet(name: str, cd: Mapping[str, Any], full: Mapping[str, list[Any]]) -> Worksheet | None:
    columns = _columns_of(name, cd)
    records = _records_of(name, cd, columns, full)
    if not records:
        return None
    return Worksheet(name, tuple(columns), tuple(records))


def read_worksheets(body: bytes | str) -> dict[str, Worksheet]:
    """Every worksheet with data in a bootstrapSession answer, as published (suppression split into flags)."""
    chunks = split_chunks(body)
    full = _data_dictionary(chunks)
    out: dict[str, Worksheet] = {}
    for name, cd in _viz_models(chunks).items():
        sheet = _sheet(str(name), cd, full)
        if sheet is not None:
            out[str(name)] = sheet
    return out


def _tabdoc_object(body: bytes | str) -> dict[str, Any]:
    try:
        text = body.decode("utf-8") if isinstance(body, bytes) else body
        obj = json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise TableauLayoutError("the Tableau filter answer is not valid JSON") from e
    if not isinstance(obj, dict):
        raise TableauLayoutError("the Tableau filter answer is not a JSON object")
    return obj


def _tabdoc_dictionary(application: Mapping[str, Any]) -> dict[str, list[Any]]:
    segs = _get(application, "dataDictionary", "dataSegments")
    if not isinstance(segs, Mapping):
        return {}
    full: dict[str, list[Any]] = {}
    _add_segments(full, segs)
    return full


def _tabdoc_models(application: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    zones = _get(application, "workbookPresModel", "dashboardPresModel", "zones")
    if not isinstance(zones, Mapping):
        return {}
    out: dict[str, Mapping[str, Any]] = {}
    for zone in zones.values():
        name = zone.get("worksheet") if isinstance(zone, Mapping) else None
        cd = _get(zone, "presModelHolder", "visual", "vizData", "paneColumnsData")
        if name and isinstance(cd, Mapping):
            out[str(name)] = cd
    return out


def read_tabdoc(body: bytes | str) -> dict[str, Worksheet]:
    """Every worksheet with data in a Tableau tabdoc answer (JSON ``vqlCmdResponse``), as published."""
    application = _get(_tabdoc_object(body), "vqlCmdResponse", "layoutStatus", "applicationPresModel")
    if not isinstance(application, Mapping):
        raise TableauLayoutError("the Tableau filter answer has no dashboard layout")
    full = _tabdoc_dictionary(application)
    out: dict[str, Worksheet] = {}
    for name, cd in _tabdoc_models(application).items():
        sheet = _sheet(name, cd, full)
        if sheet is not None:
            out[name] = sheet
    return out


def merge_worksheets(base: Mapping[str, Worksheet], update: Mapping[str, Worksheet]) -> dict[str, Worksheet]:
    """Later filter answers can be incremental: a worksheet the new answer carries replaces the old one."""
    out = dict(base)
    out.update(update)
    return out


def _flag_suppressed(record: dict[str, Any], words: Sequence[str] = ()) -> dict[str, Any]:
    """A cell the dashboard shows as "<6" stays "<6", in a flag field; its own field is left empty, never a number."""
    out = dict(record)
    for k, v in record.items():
        if (
            isinstance(v, str)
            and AGGREGATED.match(k)
            and not k.endswith(FLAG_SUFFIX)
            and (SUPPRESSED.match(v) or v.strip() in words)
        ):
            base = k.removesuffix(ALIAS_SUFFIX)
            out[base + FLAG_SUFFIX] = v.strip()
            # Both the value and its display text are emptied, whatever the value field holds: a number behind a
            # "<6" is the count the publisher chose to hide (hard rule 4).
            for field in (base, base + ALIAS_SUFFIX):
                if field in out:
                    out[field] = None
    return out


def apply_suppressed_by(record: Mapping[str, Any], suppressed_by: Mapping[str, str]) -> dict[str, Any]:
    """Empty a count wherever the dashboard shows its declared marker field suppressed ("<16") on the same mark.

    The count's own field and its alias are emptied and ``<count> flag`` holds the marker as shown, so the number
    behind a suppressed bar is never read.
    """
    out = dict(record)
    for count, marker_field in suppressed_by.items():
        marker = record.get(marker_field + FLAG_SUFFIX)
        if not marker or (count not in record and count + ALIAS_SUFFIX not in record):
            continue  # nothing shown suppressed, or this mark (another layer of the chart) has no such count
        for k in (count, count + ALIAS_SUFFIX):
            if k in out:
                out[k] = None
        out[count + FLAG_SUFFIX] = marker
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


def view_url(entry: CatalogEntry, view: str) -> str:
    base = entry.source.api_url.rstrip("/")
    return f"{base}/{view}?:embed=y&:showVizHome=no"


def _place_values(ws: Worksheet, field: str) -> set[str]:
    out: set[str] = set()
    for rec in ws.records:
        for key in (field, field + ALIAS_SUFFIX):
            val = rec.get(key)
            if val is not None and str(val).strip():
                out.add(str(val).strip())
    return out


def _compare_indices(n: int) -> tuple[int, ...]:
    if n <= 0:
        return ()
    if n == 1:
        return (0,)
    mid = n // 2
    return tuple(dict.fromkeys((0, mid, n - 1)))[:COMPARE_PLACES]


def _checked_walk(
    entry: CatalogEntry, view: Any, raw: Any, sheets: dict[str, Worksheet]
) -> list[tuple[str, dict[str, Worksheet]]]:
    """Each filter choice's worksheets: bootstrap for the first showing, then merged tabdoc answers."""
    if not view.walk_filter:
        return [("", sheets)]
    if (
        not raw.walk_choices
        or len(raw.walk_choices) != len(raw.walk_bodies)
        or len(raw.walk_choices) != len(raw.walk_shown)
    ):
        raise TableauLayoutError(
            f"{entry.id}: the dashboard view {view.view} names the filter {view.walk_filter!r}, but its places "
            "were not walked; the catalog entry needs review"
        )
    walked = _walk_steps(entry, view, raw, sheets)
    _require_walked_places(entry, view, raw.walk_choices, walked)
    return walked


def _walk_steps(
    entry: CatalogEntry, view: Any, raw: Any, sheets: dict[str, Worksheet]
) -> list[tuple[str, dict[str, Worksheet]]]:
    walked: list[tuple[str, dict[str, Worksheet]]] = []
    current = sheets
    for choice, body, shown in zip(raw.walk_choices, raw.walk_bodies, raw.walk_shown, strict=True):
        if body:
            current = merge_worksheets(current, read_tabdoc(body))
        walked.append((choice, current))
        if shown.strip() != choice:
            raise TableauLayoutError(
                f"{entry.id}: after choosing {choice!r} on {view.walk_filter}, the page showed {shown!r}"
            )
    return walked


def _require_walked_places(
    entry: CatalogEntry,
    view: Any,
    choices: Sequence[str],
    walked: Sequence[tuple[str, dict[str, Worksheet]]],
) -> None:
    field = view.walk_place_field or ""
    seen: set[str] = set()
    for _choice, current in walked:
        for ws in current.values():
            seen |= _place_values(ws, field)
    missing = [c for c in choices if c not in seen]
    if missing:
        raise TableauLayoutError(
            f"{entry.id}: the filter {view.walk_filter} lists {missing[0]!r}, which the walked answers do not show"
        )
    for i in _compare_indices(len(walked)):
        choice, current = walked[i]
        if not any(choice in _place_values(ws, field) for ws in current.values()):
            raise TableauLayoutError(
                f"{entry.id}: the page showed {choice!r} after that filter choice, but the answer does not"
            )


def _view_page(
    entry: CatalogEntry,
    view: Any,
    raw: Any,
    *,
    wanted: set[str] | None,
    left: int | None,
) -> tuple[Page, int | None]:
    sheets = read_worksheets(raw.content)
    _check_declared_captions(entry.id, view, sheets)
    walked = _checked_walk(entry, view, raw, sheets)
    recs: list[dict[str, Any]] = []
    layout: dict[str, str] = {}
    tables: list[GuardTable] = []
    seen_ws: set[str] = set()
    for choice, current in walked:
        if view.walk_filter:
            _check_declared_captions(entry.id, view, current)
        for ws_name, expected in view.worksheets.items():
            ws = _checked_sheet(entry, view, current, ws_name, expected)
            _note_sheet(entry, view, ws_name, choice, ws, seen_ws, layout, tables)
            recs.extend(_sheet_records(entry, view, ws_name, choice, ws, wanted))
    if left is not None:
        recs, left = recs[: max(0, left)], max(0, left - len(recs))
    return Page(fetch=raw, records=recs, layout=layout, tables=tuple(tables)), left


def _checked_sheet(
    entry: CatalogEntry, view: Any, current: Mapping[str, Worksheet], ws_name: str, expected: str
) -> Worksheet:
    ws = current.get(ws_name)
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
    return ws


def _note_sheet(
    entry: CatalogEntry,
    view: Any,
    ws_name: str,
    choice: str,
    ws: Worksheet,
    seen_ws: set[str],
    layout: dict[str, str],
    tables: list[GuardTable],
) -> None:
    label = (
        f"{view.view}/{ws_name}"
        if ws_name not in seen_ws or not view.walk_filter
        else f"{view.view}/{ws_name}/{choice}"
    )
    if ws_name in seen_ws and not view.walk_filter:
        return
    check_grain(f"{entry.id}: {label}", ws.captions, ws.by_caption())
    tables.append(GuardTable(label, ws.captions, ws.by_caption()))
    if ws_name not in seen_ws:
        layout[f"{view.view}/{ws_name}"] = ws.layout_hash
        seen_ws.add(ws_name)


def _sheet_records(
    entry: CatalogEntry,
    view: Any,
    ws_name: str,
    choice: str,
    ws: Worksheet,
    wanted: set[str] | None,
) -> list[dict[str, Any]]:
    recs: list[dict[str, Any]] = []
    for r in ws.records:
        if _other_place(view, ws, r, choice):
            continue
        rec = {
            **_view_tags(view),
            WORKSHEET_FIELD: ws_name,
            **apply_suppressed_by(_flag_suppressed(dict(r), view.suppression_words), view.suppressed_by),
        }
        if view.walk_filter:
            rec[FILTER_FIELD] = choice
        if wanted is not None:
            _check_flags_kept(entry.id, f"{view.view}/{ws_name}", rec, wanted)
            rec = {k: v for k, v in rec.items() if k in wanted}
        recs.append(rec)
    return recs


def _other_place(view: Any, ws: Worksheet, record: Mapping[str, Any], choice: str) -> bool:
    if not (view.walk_filter and view.walk_place_field):
        return False
    places = _place_values(Worksheet(ws.name, ws.columns, (dict(record),)), view.walk_place_field)
    return bool(places) and choice not in places


def _view_tags(view: TableauView) -> dict[str, str]:
    """What the adapter writes on every row of a view: its name and, where the catalog declares one, its period."""
    return {VIEW_FIELD: view.view, **({PERIOD_FIELD: view.period} if view.period else {})}


def pages(
    entry: CatalogEntry, fetcher: Fetcher, *, max_rows: int | None = None, fields: list[str] | None = None
) -> Iterator[Page]:
    """One page per catalogued view: the declared worksheets' records, each tagged with view and worksheet
    (and with the period, where the catalog declares the view's)."""
    spec = entry.source.tableau
    if spec is None:  # pragma: no cover - the catalog model requires it for this portal
        raise TableauLayoutError(f"{entry.id}: no tableau views are catalogued")
    left = max_rows
    wanted = set(fields) if fields else None
    for view in spec.views:
        raw = fetcher(view_url(entry, view.view))
        page, left = _view_page(entry, view, raw, wanted=wanted, left=left)
        yield page
        if left == 0:
            break  # the row limit is used up: no more views are opened


def publisher_fields(entry: CatalogEntry, fetcher: Fetcher) -> set[str]:
    """Every field the catalogued worksheets serve today, for the contract drift check.

    An aggregated field's ``<caption> flag`` is served too: the adapter writes it whenever the dashboard shows that
    field suppressed, so a contract may read it before any marker has appeared.
    """
    out = {VIEW_FIELD, WORKSHEET_FIELD}
    spec = entry.source.tableau
    for view in spec.views if spec else []:
        raw = fetcher(view_url(entry, view.view))
        sheets = read_worksheets(raw.content)
        states = [sheets]
        if view.walk_filter:
            out.add(FILTER_FIELD)
            states = [current for _choice, current in _checked_walk(entry, view, raw, sheets)]
        for current in states:
            for ws_name in view.worksheets:
                if ws_name in current:
                    out |= set(current[ws_name].fields)
                    out |= {
                        c.caption + FLAG_SUFFIX for c in current[ws_name].columns if COUNTING.match(c.caption)
                    }
        out |= {count + FLAG_SUFFIX for count in view.suppressed_by}
        out |= set(_view_tags(view))
    return out
