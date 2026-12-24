"""Shared by tests/test_compare_publications.py and the tests that import from it (moved out of that test module as-is)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from health_data_registry.query import Engine
from health_data_registry.registry import Registry, load_registry
from tests.release_blockers_helpers import CLIN, LEGIO, _lake
from tests.smoke.fixtures import ROOT, nndss

DIVISION = "EAST NORTH CENTRAL"


def _printed(rows_: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Give each row the publisher's 11-digit row order (year, week, position in the printed table) so the
    printed-under heading, and so the place kind, is read as from a real table."""
    pos: dict[tuple[str, str, str], int] = {}
    for r in rows_:
        k = (r["year"], r["week"], r["label"])
        pos[k] = pos.get(k, 0) + 1
        r["sort_order"] = f"{r['year']}{int(r['week']):02d}{pos[k]:05d}"
    return rows_


def _table(year: int, week: int, values: dict[str, tuple[str | None, str | None]], label: str = LEGIO,
           national: tuple[str | None, str | None] = (None, None), flag: str = "-") -> list[dict[str, Any]]:  # fmt: skip
    """One printed table: US RESIDENTS, a census division heading, then its areas, each (m3, m4)."""
    out = [nndss("US RESIDENTS", label, year, week, m3=national[0], m4=national[1], summary=True),
           nndss(DIVISION, label, year, week, summary=True)]  # fmt: skip
    out += [nndss(a, label, year, week, m3=m3, m4=m4, flag=flag) for a, (m3, m4) in values.items()]
    return out


def _serve(tmp: Path, rows_: list[dict[str, Any]]) -> tuple[Registry, Engine]:
    reg = load_registry(ROOT)
    return reg, _lake(tmp, reg, _printed(rows_))


ANNUAL = "cdc_nndss_annual_tables"


CLIN_FINAL = "Candida auris, Clinical\u2020"


def _annual(area: str, cases: str, header: str = CLIN_FINAL, year: int = 2023) -> dict[str, Any]:
    """One printed cell of Table 2 in the publisher's field names (synthetic)."""
    return {"Reporting Area": area, "column_header": header, "cell_text": cases, "failed_checks": "[]",
            "table_year": str(year), "printed_table": "Table 2d",
            "document_url": "https://example.invalid/synthetic/table-2d.pdf", "document_sha256": "d" * 64,
            "document_retrieved_at": "2026-01-08T00:00:00+00:00"}  # fmt: skip


def _serve_with_annual(
    tmp: Path, weekly: list[dict[str, Any]], annual: list[dict[str, Any]]
) -> tuple[Registry, Engine]:
    from health_data_registry.store import build_snapshot, write_ndjson
    from tests.conftest import raw_fetch

    reg, eng = _serve(tmp, weekly)
    # Every printed Table 2 has legend codes; one keeps the contract's flag-code check judgeable on a tiny copy.
    annual = [*annual, _annual("Guam", "\u2014")]
    f = tmp / f"{ANNUAL}.ndjson"
    write_ndjson(f, annual)
    build_snapshot(
        tmp / "lake", reg.get(ANNUAL), [raw_fetch("https://stacks.cdc.gov/view/cdc/251101", annual)], [f]
    )
    return reg, Engine(registry=reg, lake=tmp / "lake", hub=None, fetch_at_run_time=False)


def _cauris_2023(tmp: Path, annual: list[dict[str, Any]]) -> tuple[Registry, Engine]:
    return _serve_with_annual(tmp, [
        *_table(2023, 52, {"CALIFORNIA": ("1275", None), "NEVADA": ("2", None), "NEW YORK": ("50", None),
                           "NEW YORK CITY": ("200", None)}, label=CLIN, national=("3161", None)),
        *_table(2024, 52, {"CALIFORNIA": (None, "551"), "NEVADA": (None, "607"), "NEW YORK": (None, "52"),
                           "NEW YORK CITY": (None, "190")}, label=CLIN, national=(None, "3200")),
    ], annual)  # fmt: skip
