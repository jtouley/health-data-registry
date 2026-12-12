"""Live contract test for the ArboNET state-by-year sources beside West Nile (#561), www.cdc.gov.

Fetches each disease's CSV at test time with the project's own guard, reads it through the adapter, writes nothing
to disk, and checks the contract's structural facts: the declared columns, the two types of case, one row per type,
year and state, years as four digits or CDC's one cumulative period, neuroinvasive never above all cases, each
cumulative row equal to its yearly rows, and the map's four bands.
"""

from __future__ import annotations

import re
from collections import defaultdict
from typing import Any

import pytest

from health_data_registry.adapters.https_file import read_records
from health_data_registry.fetch import fetch
from health_data_registry.registry import load_registry
from health_data_registry.source_config import HttpsFileConfig
from tests.integration import _live

pytestmark = pytest.mark.network
IDS = ["cdc_arbonet_pow", "cdc_arbonet_eee", "cdc_arbonet_lac", "cdc_arbonet_sle", "cdc_arbonet_jcv"]
ALL, NEURO = "All disease cases", "Neuroinvasive disease cases"
Live = tuple[str, list[str], list[dict[str, Any]]]


@pytest.fixture(scope="module", params=IDS)
def live(request: pytest.FixtureRequest) -> Live:
    entry = load_registry().get(request.param).entry
    cfg = entry.source.config()
    assert isinstance(cfg, HttpsFileConfig)
    got = fetch(entry.source.api_url, allowed_hosts=frozenset({entry.source.host}), timeout=_live.TIMEOUT_S)
    header, records, _prov = read_records(entry, cfg, got.content)
    return request.param, header, [dict(r) for r in records]


def test_contract_fields_are_served(live: Live) -> None:
    ds_id, header, records = live
    _cat, con, _sem = _live.load(ds_id)
    added = {"document_url", "document_sha256", "document_retrieved_at"}  # the adapter's, not the publisher's
    stub = [{**r, **dict.fromkeys(added, "x")} for r in records]
    _live.check_structure(con, stub, set(header) | added)


def test_the_layout_the_contract_reads(live: Live) -> None:
    _ds, _header, records = live
    keys = [(r["Type"], r["Year"], r["State"]) for r in records]
    assert len(keys) == len(set(keys))
    assert {r["Type"] for r in records} == {ALL, NEURO}
    assert all(re.fullmatch(r"[0-9]{4}(-[0-9]{4})?", r["Year"]) for r in records)
    assert len({r["Year"] for r in records if "-" in r["Year"]}) == 1
    assert all(r["Reported Cases"].isdigit() and int(r["Reported Cases"]) >= 1 for r in records)
    assert {r["Legend categories"] for r in records} <= {"1 to 3", "4 to 6", "7 to 10", ">10"}


def test_neuroinvasive_is_part_of_all_cases_and_the_period_totals_its_years(live: Live) -> None:
    _ds, _header, records = live
    count = {(r["Type"], r["Year"], r["State"]): int(r["Reported Cases"]) for r in records}
    for (t, y, s), n in count.items():
        if t == NEURO:
            every = count.get((ALL, y, s))
            assert every is not None, f"a neuroinvasive row with no all-cases row: {(y, s)}"
            assert n <= every, (y, s)
    years: dict[tuple[str, str], int] = defaultdict(int)
    for (t, y, s), n in count.items():
        if "-" not in y:
            years[(t, s)] += n
    for (t, y, s), n in count.items():
        if "-" in y:
            assert years[(t, s)] == n, (t, s)
