"""Optional live QA for compare_publications (#903): one year's count of one condition as CDC printed it three times,
reconciled reporting area by reporting area, the way the registry's own declarations match the areas.

The three printings: 2023's week-52 weekly table (its current-year running total, m3), 2024's week-52 weekly table
(its prior-year running total, m4, the same 2023 weeks printed again) and CDC's finalized annual Table 2d for 2023.
2023 has 52 MMWR weeks, so week 52 covers the whole year, the only comparison the finalized table belongs in.

It checks structural facts only: Table 2d prints the header the semantic model declares and adds up to its own
printed totals; every declared area link names a row each table prints; each area matches at most once on each side;
the 50 states, DC, New York City, New York without New York City and Puerto Rico match across all three; and every
cell is either a number or one of its publisher's declared codes. It never asserts that the printings agree: they
are different publications, and a difference is data, never a defect (ADR 0018). Run with `-s` to print the
three-way table, which docs/dev/publication-revisions.md compares with compare_publications' own answer.

Marker network: fetches at test time through the crawler's polite getter (Table 2d) and the catalog's own host
(the weekly tables), and writes nothing. No CDC figure is in git (hard rule 5)."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Mapping
from typing import Any, NamedTuple

import pytest

from health_data_registry import geo, revisions
from health_data_registry.adapters.pdf_table import item_document, read_document
from health_data_registry.crawl import fetcher, shared_robots
from health_data_registry.registry import Column, Registry, label_key, load_registry
from health_data_registry.source_config import PdfTableConfig
from tests.integration import _live

WEEKLY, ANNUAL = "cdc_nndss_weekly", "cdc_nndss_annual_tables"
LABEL = "Candida auris, clinical"
YEAR, WEEK = 2023, 52
# Table 2d of the 2023 annual tables (the catalog's declared item page for it), the table that prints C. auris.
TABLE_2D = "https://stacks.cdc.gov/view/cdc/251101"
pytestmark = pytest.mark.network

Key = tuple[str, str]


class Cell(NamedTuple):
    """One printed cell: the area as printed, its number (None when it prints none) and its code, if any."""

    area: str
    value: float | None
    code: str | None


class Printings(NamedTuple):
    registry: Registry
    src: revisions.FinalSource
    header_cells: list[dict[str, Any]]  # Table 2d's cells under the declared header
    table_year: set[str | None]
    printed_table: set[str | None]
    weekly: dict[str, list[dict[str, str]]]  # "2023" and "2024": the week-52 rows for LABEL


@pytest.fixture(scope="module")
def printings() -> Printings:
    reg = load_registry()
    src = revisions._finalized_source(reg, reg.get(WEEKLY), LABEL)
    assert src is not None, f"no finalized table declares {LABEL!r}"
    entry = reg.get(ANNUAL).entry
    cfg = entry.source.config()
    assert isinstance(cfg, PdfTableConfig) and TABLE_2D in (cfg.item_pages or [])
    get = fetcher(reg, None, robots=shared_robots(reg))
    page = get(TABLE_2D)
    pdf = get(item_document(entry, cfg, page.content, page.url))
    doc = read_document(cfg, pdf.content, uses=entry.source.extensions, url=pdf.url)
    cells = [r for r in doc.records if r["column_header"] == src.header]
    cat, _con, _sem = _live.load(WEEKLY)
    weekly = {
        str(y): _live.get_json(
            cat,
            _live.with_query(
                cat["source"]["api_url"],
                {"$query": f"SELECT * WHERE label = '{LABEL}' AND year = '{y}' AND week = {WEEK} LIMIT 500"},
            ),
        )
        for y in (YEAR, YEAR + 1)
    }
    return Printings(
        reg, src, cells, {r.get("table_year") for r in cells}, {r.get("printed_table") for r in cells}, weekly
    )


def _final(p: Printings) -> list[Cell]:
    col = p.src.dataset.contract.column("cases")
    sep = col.thousands_separator
    out = []
    for r in p.header_cells:
        text = str(r["cell_text"]).strip()
        n = _live.plain_number(text, sep)
        out.append(Cell(str(r["Reporting Area"]), n, None if n is not None else text))
    return out


def _weekly(p: Printings, year: str, measure: str) -> list[Cell]:
    out = []
    for r in p.weekly[year]:
        raw = r.get(measure)
        n = None if raw in (None, "") else _live.plain_number(raw)
        out.append(Cell(r["states"], n, None if n is not None else r.get(f"{measure}_flag")))
    return out


def _keyed(
    col: Column, cells: list[Cell], declared: Mapping[str, str]
) -> tuple[dict[Key, list[Cell]], list[str]]:
    by: dict[Key, list[Cell]] = {}
    unmatched = []
    for c in cells:
        k = revisions.match_key(col, c.area, declared)
        if k is None:
            unmatched.append(c.area)
        else:
            by.setdefault(k, []).append(c)
    return by, unmatched


def _three(p: Printings) -> tuple[dict[Key, list[Cell]], dict[Key, list[Cell]], dict[Key, list[Cell]]]:
    w = p.registry.get(WEEKLY)
    wcol = w.contract.column(w.semantic.dimension("reporting_area").column)
    acol = p.src.dataset.contract.column(p.src.dataset.semantic.dimension("reporting_area").column)
    original, _ = _keyed(wcol, _weekly(p, str(YEAR), "m3"), p.src.provisional_areas)
    later, _ = _keyed(wcol, _weekly(p, str(YEAR + 1), "m4"), p.src.provisional_areas)
    final, _ = _keyed(acol, _final(p), p.src.finalized_areas)
    return original, later, final


def test_table_2d_prints_the_declared_header_for_the_year_and_adds_up(printings: Printings) -> None:
    p = printings
    assert p.header_cells, f"Table 2d no longer prints {p.src.header!r}"
    assert p.table_year == {str(YEAR)} and p.printed_table == {"Table 2d"}
    failed = [
        (r["Reporting Area"], f) for r in p.header_cells if (f := json.loads(r.get("failed_checks") or "[]"))
    ]
    assert not failed, f"Table 2d's {p.src.header} column doesn't add up to its own printed totals: {failed}"


def test_every_declared_area_link_names_a_row_each_table_prints(printings: Printings) -> None:
    p = printings
    finalized = {label_key(r["Reporting Area"]) for r in p.header_cells}
    for y in (str(YEAR), str(YEAR + 1)):
        weekly = {label_key(r["states"]) for r in p.weekly[y]}
        for prov, fin in p.src.provisional_areas.items():
            assert prov in weekly, f"the {y} weekly table no longer prints {prov!r}"
            assert fin in finalized, f"Table 2d no longer prints {fin!r}"


def test_each_area_matches_at_most_once_in_each_table(printings: Printings) -> None:
    for name, side in zip(("the 2023 table", "the 2024 table", "Table 2d"), _three(printings), strict=True):
        twice = {k: [c.area for c in v] for k, v in side.items() if len(v) > 1}
        assert not twice, f"{name}: these areas would be ambiguous keys: {twice}"


def test_the_jurisdictions_match_across_all_three(printings: Printings) -> None:
    original, later, final = _three(printings)
    common = set(original) & set(later) & set(final)
    # The 50 states and DC, less New York, which NNDSS prints as two parts (matched below).
    states = {
        ("place", pl.name)
        for pl in geo.places()
        if pl.level == "state" and not geo.is_territory(geo.key_of(pl)) and pl.name != "New York"
    }
    assert len(states) == 50
    missing = sorted(k[1] for k in states - common)
    assert not missing, f"no three-way match for {missing}"
    kinds = Counter(k[0] for k in common)
    assert kinds["part of a place"] >= 1  # New York without New York City, matched by its partialPlaces words
    assert ("declared area", label_key("New York City")) in common
    assert ("place", "Puerto Rico") in common
    assert len(common) >= 50 + 3  # 49 states and DC; New York's part and NYC; Puerto Rico


def test_every_cell_is_a_number_or_a_declared_code(printings: Printings) -> None:
    p = printings
    codes = set(p.src.dataset.contract.column("cases").missing_codes)
    for c in _final(p):
        assert c.value is not None or c.code in codes, f"Table 2d: {c.area} prints {c.code!r}"
    flags = {code for code, _ in p.registry.get(WEEKLY).contract.column("m3_flag").flag_codes}
    for y, m in ((str(YEAR), "m3"), (str(YEAR + 1), "m4")):
        for c in _weekly(p, y, m):
            assert c.value is not None or c.code in flags, f"the {y} table: {c.area} has {c.code!r}"


def test_the_three_way_table_accounts_for_every_area(printings: Printings) -> None:
    """The reconciliation itself, printed for a person (pytest -s); it asserts only that every area is counted once."""
    original, later, final = _three(printings)
    keys = sorted(set(original) & set(later) & set(final), key=lambda k: k[1])
    tally: Counter[str] = Counter()
    lines = [f"{'area':45} {YEAR} wk{WEEK}  {YEAR + 1} wk{WEEK}  Table 2d"]
    for k in keys:
        o, lt, f = original[k][0], later[k][0], final[k][0]
        vals = [x.value for x in (o, lt, f)]
        if None in vals:
            tally["a code in at least one printing"] += 1
        elif vals[0] == vals[1] == vals[2]:
            tally["all three print the same number"] += 1
        elif vals[1] == vals[2]:
            tally["the later weekly figure equals the finalized one"] += 1
        elif vals[0] == vals[2]:
            tally["the original weekly figure equals the finalized one"] += 1
        else:
            tally["three different numbers"] += 1
        shown = [str(int(x.value)) if x.value is not None else str(x.code) for x in (o, lt, f)]
        lines.append(f"{k[1][:45]:45} {shown[0]:>9}  {shown[1]:>9}  {shown[2]:>8}")
    print("\n".join([*lines, "", *(f"{n:3} {what}" for what, n in tally.most_common())]))
    assert sum(tally.values()) == len(keys)
