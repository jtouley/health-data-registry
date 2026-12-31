"""Shared helpers for live contract tests: fetch a small slice from the publisher at test time.

Nothing fetched here is written to disk. Requests go only to the catalog's own host, over HTTPS,
with plain urllib (which honours HTTPS_PROXY and SSL_CERT_FILE when a sandbox needs them).
"""

from __future__ import annotations

import json
import os
import re
import ssl
import urllib.parse
import urllib.request
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

import duckdb
import yaml

from health_data_registry.adapters import pages
from health_data_registry.crawl import fetcher, shared_robots
from health_data_registry.registry import SemanticModel, load_registry, unpinned_non_additive
from health_data_registry.staging import PLAIN_NUMBER, ungroup, ungrouped_sql

ROOT = Path(__file__).resolve().parents[2]
TIMEOUT_S = 60


class NonAdditive(AssertionError):
    """The metric would add up values that overlap or count different things; the compiler refuses it."""


def load(dataset_id: str) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Return (catalog entry, contract, semantic model) as plain dicts."""
    cat = yaml.safe_load((ROOT / "catalog" / f"{dataset_id}.yaml").read_text(encoding="utf-8"))
    con = yaml.safe_load((ROOT / cat["contract"]).read_text(encoding="utf-8"))
    sem = yaml.safe_load((ROOT / cat["semantic_model"]).read_text(encoding="utf-8"))
    return cat, con, sem


def as_refreshed(dataset_id: str) -> list[dict[str, Any]]:
    """Every record of a source, read the way a refresh reads it: the catalog's own host, the polite getter."""
    reg = load_registry()
    got = pages(reg.get(dataset_id).entry, fetcher(reg, None, robots=shared_robots(reg)))
    return [r for page in got for r in page.records]


def get_bytes(cat: Mapping[str, Any], url: str) -> bytes:
    """The catalogued URL's body, HTTPS and the catalog host only, kept in memory."""
    parts = urllib.parse.urlsplit(url)
    assert parts.scheme == "https", url
    assert parts.hostname == cat["source"]["host"], f"{parts.hostname} is not the catalog host"
    ctx = ssl.create_default_context(cafile=os.environ.get("SSL_CERT_FILE") or None)
    headers = {"User-Agent": "health-data-registry-tests"}
    req = urllib.request.Request(url, headers=headers)  # noqa: S310 (https and host asserted above)
    with urllib.request.urlopen(req, timeout=TIMEOUT_S, context=ctx) as resp:  # noqa: S310 (https asserted)
        return resp.read()


def get_json(cat: Mapping[str, Any], url: str) -> Any:
    return json.loads(get_bytes(cat, url))


def with_query(base: str, params: Mapping[str, str]) -> str:
    return base + "?" + urllib.parse.urlencode(params, quote_via=urllib.parse.quote)


def soql(cat: Mapping[str, Any], query: str) -> Any:
    """The rows one SoQL query of a Socrata source returns."""
    return get_json(cat, with_query(cat["source"]["api_url"], {"$query": query}))


def load_socrata(dataset_id: str, query: str) -> tuple[Any, Any, Any, Any, Any]:
    """load(), the rows of one SoQL query, and the dataset's Socrata metadata."""
    cat, con, sem = load(dataset_id)
    meta = get_json(cat, f"https://{cat['source']['host']}/api/views/{cat['source']['dataset']}.json")
    return cat, con, sem, soql(cat, query), meta


def schema(con: Mapping[str, Any]) -> dict[str, Any]:
    return con["schema"][0]


def custom(item: Mapping[str, Any]) -> dict[str, Any]:
    return {c["property"]: c["value"] for c in item.get("customProperties") or []}


def flag_codes(item: Mapping[str, Any]) -> set[str]:
    """A flag column's codes, from its enum or its flagCodes: a contract uses one of them (ADR 0007)."""
    return {str(v["value"]) for v in item.get("enum") or []} or {
        str(c) for c in custom(item).get("flagCodes") or {}
    }


def properties(con: Mapping[str, Any]) -> list[dict[str, Any]]:
    return schema(con)["properties"]


def check_structure(con: Mapping[str, Any], rows: list[dict[str, Any]], served_fields: Iterable[str]) -> None:
    """Every sourceField is served; required fields are filled; measures hold numbers (digit grouping as the
    contract declares) or missingCodes."""
    assert rows, "publisher returned no rows for the test slice"
    served = set(served_fields)
    # The codes a flag column keeps in place of its measure's number (inlineCodes): declared, so allowed there.
    inline: dict[str, set[str]] = {}
    for p in properties(con):
        cp = custom(p)
        if cp.get("inlineCodes") and cp.get("flagFor"):
            inline.setdefault(str(cp["flagFor"]), set()).update(flag_codes(p))
    for p in properties(con):
        cp = custom(p)
        src = cp["sourceField"]
        assert src in served, f"{p['name']}: source field {src!r} is no longer served"
        if p.get("required"):
            empty = [r for r in rows if r.get(src) in (None, "")]
            assert not empty, f"{p['name']}: required field empty in {len(empty)} rows"
        if cp["role"] == "measure":
            allowed = {str(c) for c in cp.get("missingCodes") or []} | inline.get(p["name"], set())
            sep = cp.get("thousandsSeparator")
            for r in rows:
                v = r.get(src)
                if v in (None, ""):
                    continue
                if plain_number(v, sep) is None:
                    assert str(v) in allowed, (
                        f"{p['name']}: non-numeric value {v!r} is not a declared missing code"
                    )


def plain_number(value: Any, sep: str | None = None) -> float | None:
    """The publisher's text read as staging reads it: digit grouping dropped only from whole groups of three, and
    only a plain decimal number accepted ('1,5', 'NaN' and 'inf' are not numbers here, as they are not there)."""
    text = ungroup(str(value).strip(), sep)
    return float(text) if re.fullmatch(PLAIN_NUMBER, text) else None


def duckdb_metric(
    con: Mapping[str, Any],
    sem: Mapping[str, Any],
    rows: list[dict[str, Any]],
    metric: str,
    filters: Mapping[str, Any],
) -> float | None:
    """Compute a metric the way the semantic model says: rename and cast per contract, then SQL.

    The compiler's guard applies here too: a summed metric whose non-additive dimensions are neither pinned by its
    own filters nor by `filters` raises NonAdditive, as compile_metric refuses it, so a live check never asserts a
    sum the product won't compute.
    """
    model = SemanticModel.model_validate(sem)
    pinned = [d.name for d in model.dimensions if d.column in filters]
    loose = unpinned_non_additive(model, model.metric(metric), pinned)
    if loose:
        raise NonAdditive(f"{metric} would add up across {', '.join(loose)}")
    props = properties(con)
    db = duckdb.connect()
    db.execute("CREATE TABLE raw (j JSON)")
    db.executemany("INSERT INTO raw VALUES (?)", [[json.dumps(r)] for r in rows])
    cols = []
    for p in props:
        src = custom(p)["sourceField"].replace("'", "''")
        typ = p["physicalType"]
        text = f"j->>'$.\"{src}\"'"
        sep = custom(p).get("thousandsSeparator")
        if sep and typ in ("BIGINT", "INTEGER", "DOUBLE"):  # digit grouping the contract declares: '1,234'
            text = ungrouped_sql(
                text, sep
            )  # staging's own rule: only whole groups of three, the literal escaped
        if typ == "BIGINT":  # publishers send '176.0' for counts
            expr = f"TRY_CAST(TRY_CAST({text} AS DOUBLE) AS BIGINT)"
        else:
            expr = f"TRY_CAST({text} AS {typ})"
        cols.append(f'{expr} AS "{p["name"]}"')
    db.execute(f"CREATE TABLE t AS SELECT {', '.join(cols)} FROM raw")
    m = next(x for x in sem["metrics"] if x["name"] == metric)
    measure = next(x for x in sem["measures"] if x["name"] == m["measure"])
    where = list(m.get("filters") or [])
    total = custom(schema(con)).get("totalRows", "none")
    if m["exclude_total_rows"] and total != "none":
        where.append(f"NOT coalesce(({total}), false)")
    params = []
    for col, val in filters.items():
        where.append(f'"{col}" = ?')
        params.append(val)
    agg = "sum" if m["aggregation"] == "sum" else "any_value"
    sql = f'SELECT {agg}("{measure["column"]}"), count(*) FROM t WHERE {" AND ".join(where) or "true"}'
    value, n = db.execute(sql, params).fetchone()
    if m["aggregation"] == "none":
        assert n == 1, f"{metric} with {dict(filters)} matched {n} rows; a non-summed metric must pin one row"
    return None if value is None else float(value)
