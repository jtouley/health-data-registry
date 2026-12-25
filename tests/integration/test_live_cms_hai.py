"""Live contract test for cms_hai_state, cms_hai_national and cms_hai_hospital (CMS Provider Data Catalog, data.cms.gov).

Reads each dataset the way a refresh does: the metadata record at the catalog's api_url, the link the metastore_url
extension resolves from it, checked against the entry's own scope, and the CSV it names, all through the project's
own fetch guard, writing nothing to disk. Then checks the contracts' structural facts: the declared columns, one row
per key, the Measure IDs and names, the footnote codes, the 'Not Available' rows, each limit bracketing its SIR, and
one reporting period. Sockets are used here only (marker network).
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pytest

from health_data_registry.adapters import pages
from health_data_registry.adapters.row_guard import RowLevelRefused, check_grain
from health_data_registry.fetch import fetch
from health_data_registry.registry import load_registry
from health_data_registry.store import RawFetch
from tests.integration import _live

pytestmark = pytest.mark.network

Rows = list[dict[str, Any]]


def _getter(host: str) -> Callable[[str], RawFetch]:
    # As the real polite getter does for a resolving source (crawl.fetcher): no redirect is followed here, so each
    # hop comes back to https_file, which checks it against the entry's scope_paths before asking for it.
    def get(url: str) -> RawFetch:
        got = fetch(url, allowed_hosts=frozenset({host}), timeout=_live.TIMEOUT_S, max_redirects=0)
        return RawFetch(url=got.url, content=got.content, sha256=hashlib.sha256(got.content).hexdigest(),
                        retrieved_at=datetime.now(UTC))  # fmt: skip

    return get


def _read(ds: str) -> tuple[list[str], Rows]:
    entry = load_registry().get(ds).entry
    got = list(pages(entry, _getter(entry.source.host)))
    assert len(got) == 2 and got[1].records == [], "the file, then the metadata page that named it"
    data = got[0]
    assert data.provenance["resolved_from"] == entry.source.api_url
    assert data.fetch.url.endswith("/" + entry.source.extensions[0].args["file_name"])
    rows = [dict(r) for r in data.records]
    return list(rows[0]), rows


@pytest.fixture(scope="module")
def state() -> tuple[list[str], Rows]:
    return _read("cms_hai_state")


@pytest.fixture(scope="module")
def hospital() -> tuple[list[str], Rows]:
    return _read("cms_hai_hospital")


@pytest.fixture(scope="module")
def national() -> tuple[list[str], Rows]:
    return _read("cms_hai_national")


def _enum(ds: str, column: str) -> set[str]:
    _cat, con, _sem = _live.load(ds)
    (p,) = [p for p in _live.properties(con) if p["name"] == column]
    return {str(e["value"]) for e in p["enum"]}


def _flag_codes(ds: str) -> set[str]:
    _cat, con, _sem = _live.load(ds)
    (p,) = [p for p in _live.properties(con) if p["name"] == "footnote"]
    return set(_live.custom(p)["flagCodes"])


def _labels(ds: str) -> set[str]:
    cat, _con, _sem = _live.load(ds)
    return set(cat["conditions"]["labels"])


@pytest.mark.parametrize("ds", ["cms_hai_state", "cms_hai_national"])
def test_contract_fields_are_served(ds: str, state: Any, national: Any) -> None:
    header, rows = state if ds == "cms_hai_state" else national
    _cat, con, _sem = _live.load(ds)
    _live.check_structure(con, rows, header)


def test_state_one_row_per_state_measure_and_period(state: Any) -> None:
    _h, rows = state
    keys = [(r["State"], r["Measure ID"], r["Start Date"], r["End Date"]) for r in rows]
    assert len(keys) == len(set(keys))
    assert len({(r["Start Date"], r["End Date"]) for r in rows}) == 1  # one reporting period per release


def test_state_measures_names_and_footnotes_are_the_contracts(state: Any) -> None:
    _h, rows = state
    assert {r["Measure ID"] for r in rows} <= _enum("cms_hai_state", "measure_id")
    assert {r["Measure Name"] for r in rows} <= _labels("cms_hai_state")
    assert {r["Footnote"] for r in rows if r["Footnote"]} <= _flag_codes("cms_hai_state")
    # 'Not Available' always carries a footnote saying why, so an empty value is never read as a zero
    assert all(r["Footnote"] for r in rows if r["Score"] == "Not Available")


def test_state_limits_bracket_each_sir(state: Any) -> None:
    _h, rows = state
    val = {(r["State"], r["Measure ID"]): r["Score"] for r in rows}
    checked = 0
    for (place, mid), sir in val.items():
        if not mid.endswith("_SIR") or sir == "Not Available":
            continue
        lo = val.get((place, mid.replace("_SIR", "_CILOWER")))
        hi = val.get((place, mid.replace("_SIR", "_CIUPPER")))
        if lo in (None, "Not Available") or hi in (None, "Not Available"):
            continue
        assert float(lo) <= float(sir) <= float(hi), (place, mid)
        checked += 1
    assert checked


def test_national_one_sir_per_measure(national: Any) -> None:
    _h, rows = national
    ids = [r["Measure ID"] for r in rows]
    assert len(ids) == len(set(ids)) and set(ids) <= _enum("cms_hai_national", "measure_id")
    assert {r["Measure Name"] for r in rows} <= _labels("cms_hai_national")
    assert {r["Footnote"] for r in rows if r["Footnote"]} <= _flag_codes("cms_hai_national")


def test_hospital_file_is_a_facility_table(hospital: tuple[list[str], Rows]) -> None:
    """The declaration ADR 0032 rests on: the real file passes the row guard as one row per facility, and not
    without the declaration; every contract field is served; one row per hospital and measure."""
    header, rows = hospital
    entry = load_registry().get("cms_hai_hospital").entry
    check_grain("cms_hai_hospital", header, rows, entry.facility_id)
    with pytest.raises(RowLevelRefused):
        check_grain("cms_hai_hospital", header, rows)
    _cat, con, _sem = _live.load("cms_hai_hospital")
    # "hospital" is the column label_columns makes in staging: the name with its state.
    named = [{**r, "hospital": f"{r['Facility Name']}, {r['State']}"} for r in rows]
    _live.check_structure(con, named, [*header, "hospital"])
    keys = [(r["Facility ID"], r["Measure ID"], r["Start Date"], r["End Date"]) for r in rows]
    assert len(keys) == len(set(keys))
