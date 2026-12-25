"""One live check for every source that has no live test of its own, stored or read live.

A source has its own when another tests/integration/test_live_*.py names its id; a new plain source therefore needs
no file here. Sources read with a browser (catalog `browser: true`) are left out: the nightly run installs none. Each is read the way a refresh reads it (the catalog's own host, the polite getter), staged by its
contract in memory, and fails on a failed error rule of the contract, a rule that errors, a repeated key or no rows.
Nothing is written. A plausibility range belongs in the contract's quality rules, never here.

A read that stops at MAX_ROWS is a sample: rules about the whole load (row counts, sums, SQL reconciliations) can't
be judged on it, so only the has-rows check, the listed-values rules and the key are. A source with a staging
extension is read whole, since a cap could cut off what the extension reads beside the rows.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import duckdb
import pytest

from health_data_registry import quality
from health_data_registry import transform_gen as tg
from health_data_registry.adapters import adapter_type, pages
from health_data_registry.crawl import fetcher, shared_robots
from health_data_registry.live import LiveProvenance, load_live
from health_data_registry.registry import Dataset, load_registry

pytestmark = pytest.mark.network

MAX_ROWS = 50_000


def _without_own_test() -> tuple[str, ...]:
    here = Path(__file__)
    others = "".join(p.read_text(encoding="utf-8") for p in here.parent.glob("test_live_*.py") if p != here)
    named = set(re.findall(r"[a-z0-9_]+", others))
    reg = load_registry()
    readable = {ds.id: ds for ds in [*tg.stored(reg), *tg.live_only(reg)]}
    return tuple(sorted(i for i, ds in readable.items() if i not in named and _plain_read(ds)))


def _plain_read(ds: Dataset) -> bool:
    """True where a refresh reads the source through an adapter, over plain HTTPS."""
    return adapter_type(ds.entry).pages is not None and not ds.entry.source.browser


def _read(ds: Dataset) -> tuple[list[dict[str, Any]], bool]:
    """The source's records as a refresh reads them, and whether the read stopped at the cap."""
    reg = load_registry()
    cap = None if ds.entry.source.extensions else MAX_ROWS
    get = fetcher(reg, None, robots=shared_robots(reg))
    fields = sorted({c.source_field for c in ds.contract.columns})
    # Values as text, as a refresh writes them (store.write_ndjson) and a live read holds them.
    records = [
        {k: None if v is None else str(v) for k, v in r.items()}
        for page in pages(ds.entry, get, max_rows=cap, fields=fields)
        for r in page.records
    ]
    return records, cap is not None and len(records) >= cap


def _failures(ds: Dataset, records: list[dict[str, Any]], sampled: bool) -> list[str]:
    con = duckdb.connect()
    staged = load_live(con, ds, records, provenance=LiveProvenance("live-test", ("0" * 64,)))
    rules = {r.id: r for r in quality.rules_for(ds.contract)}
    whole_load_only = {
        i for i, r in rules.items() if r.metric != "invalidValues" and i != quality.has_rows_rule().id
    }
    skipped = whole_load_only if sampled else set()
    found = [f"rule error {e['test']}: {e['error']}" for e in staged.quality.rule_errors]
    found += [
        f"{r['test']} {r['status']}: {r['checks']} (observed {r['observed']}, expected {r['expected']})"
        for r in staged.quality.results
        if r["severity"] != "warn" and r["status"] != "pass" and r["test"] not in skipped
    ]
    key = tg.primary_key(ds.contract)
    if key:
        columns = ", ".join(tg._q(k) for k in key)
        repeated = con.execute(
            f"SELECT {columns}, count(*) FROM {tg._q(ds.id)} GROUP BY ALL HAVING count(*) > 1 LIMIT 3"
        ).fetchall()
        found += [f"repeated key ({columns}): {row}" for row in repeated]
    return found


# (None,) when every source has its own test: one passing case, not an empty list pytest would skip.
@pytest.mark.parametrize("dataset_id", _without_own_test() or (None,))
def test_a_source_reads_as_its_contract_says(dataset_id: str | None) -> None:
    if dataset_id is None:
        return
    ds = load_registry().get(dataset_id)
    records, sampled = _read(ds)
    assert records, "the publisher returned no rows"
    failures = _failures(ds, records, sampled)
    assert not failures, "\n".join(failures)
