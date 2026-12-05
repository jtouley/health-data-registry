"""Live sources: restricted-licence data (e.g. WHO GHO, under WHO's dataset terms) served per request, never stored.

Share-alike terms would attach to anything derived from these sources, so nothing derived from them is ever
written to disk: no lake snapshot, no Parquet, no DuckDB file, no cache of the normalised table. The server
fetches the publisher's response over HTTPS when a question needs it, keeps the parsed records in memory for at
most LIVE_TTL_S seconds (a short-lived in-memory cache, so one question's several reads hit the publisher
once), and runs the source's own dbt models over them in an in-memory DuckDB: staging, then intermediate, then
the mart (the maintainer's decision of 2 Dec 2026; ADR 0009's note). Answers come from the mart, with each flag,
its meaning and each row's provenance as a stored source's models give them. The models' SQL was compiled once by
`make contracts` (live_models.yml, beside this file), never by dbt at request time, and it is the dbt models' own
SQL with only the relation names changed (tests/test_live_models.py). Every answer that uses them carries the
publisher's attribution, the licence and its terms URL.

A dashboard read with the browser (``source.browser``) costs far more: one page load per catalogued view, at
least 10 s apart (crawl.Robots), so a six-view dashboard takes a few minutes to read. Its parsed records are kept
in memory for DASHBOARD_TTL_S instead, still never on disk, and every answer says so in its provenance notes, with
the time of the read. Only the first question in that time waits for the dashboard.
"""

from __future__ import annotations

import functools
import hashlib
import re
import time
from dataclasses import dataclass
from datetime import UTC
from importlib import resources
from typing import Any

import duckdb
import yaml

from health_data_registry.registry import Dataset
from health_data_registry.staging import (
    CompiledStaging,
    Staged,
    check_rules,
    raw_fields,
    stage_checked,
    stage_entry,
)
from health_data_registry.store import Manifest, RawFetch

LIVE_TTL_S = 600.0  # how long parsed publisher records stay in memory; never written to disk
# How long a browser-read dashboard's records stay in memory (never on disk): its read takes minutes, its data
# change daily at most (weekly, annual or archived for the four Michigan dashboards).
DASHBOARD_TTL_S = 3600.0


def ttl_s(ds: Dataset) -> float:
    """How long this source's live records are kept in memory."""
    return DASHBOARD_TTL_S if ds.entry.source.browser else LIVE_TTL_S


def kept_note(ds: Dataset, retrieved_at: str) -> str:
    """The provenance note that says how long a live read is reused, in plain words."""
    minutes = round(ttl_s(ds) / 60)
    why = (
        "a dashboard takes a few minutes to read, so "
        if ds.entry.source.browser
        else "so one question's several lookups read the publisher once, "
    )
    return (
        f"Read live from the publisher at {retrieved_at[:16].replace('T', ' ')} UTC; {why}this read is kept in this "
        f"server's memory (never on disk) for up to {minutes} minutes and reused by answers in that time."
    )


def is_live(ds: Dataset) -> bool:
    """A source whose terms forbid redistribution is served live, unless it is kept in its own private store
    (``private_store: true``, read through private.read_rows)."""
    return ds.entry.tier == "live"


def attribution(ds: Dataset) -> str:
    e = ds.entry
    return (
        f"Data from {e.publisher}, used under {_licence_name(e.licence.id)} ({e.licence.terms_url}); fetched live "
        f"from the publisher for this answer and not stored. Cite as: {e.citation}"
    )


def _licence_name(licence_id: str) -> str:
    return {
        "CC-BY-NC-SA-3.0-IGO": "CC BY-NC-SA 3.0 IGO",
        "WHO-DATASET-TERMS": "WHO's Terms and Conditions for datasets",
    }.get(licence_id.upper(), licence_id)


@dataclass(frozen=True)
class LiveTable:
    records: list[dict[str, Any]]
    manifest: Manifest
    fetched: float  # time.monotonic() when fetched
    dashboard: bool = False  # read with the browser: kept for DASHBOARD_TTL_S rather than LIVE_TTL_S

    def fresh(self, now: float | None = None) -> bool:
        ttl = DASHBOARD_TTL_S if self.dashboard else LIVE_TTL_S
        return ((now if now is not None else time.monotonic()) - self.fetched) < ttl


def fetch_live(ds: Dataset, get: Any) -> LiveTable:
    """Page through the publisher in memory and describe the result; nothing touches the disk."""
    from health_data_registry.adapters import method_digest, pages
    from health_data_registry.crawl import override_notes

    fields = sorted({c.source_field for c in ds.contract.columns})
    records: list[dict[str, Any]] = []
    fetches: list[RawFetch] = []
    layouts: dict[str, str] = {}
    for page in pages(ds.entry, get, fields=fields, live=True):
        fetches.append(page.fetch)
        layouts.update(page.layout)
        records += [{k: (None if v is None else str(v)) for k, v in r.items()} for r in page.records]
    if not fetches:
        raise ValueError(f"{ds.id}: the publisher returned nothing")
    retrieved = max(f.retrieved_at for f in fetches).astimezone(UTC)
    digest = hashlib.sha256("".join(f.sha256 for f in fetches).encode()).hexdigest()[:12]
    m = Manifest(
        dataset=ds.id,
        snapshot_id=f"live-{retrieved:%Y%m%dT%H%M%SZ}-{digest}",
        contract_version=ds.contract.version,
        semantic_version=ds.semantic.version,
        catalog_status=ds.entry.status,
        retrieved_at=retrieved.isoformat(),
        source_urls=[f.url for f in fetches],
        raw_sha256=[f.sha256 for f in fetches],
        row_count=len(records),
        licence=ds.entry.licence.id,
        redistribution=False,
        partial=False,
        origin="publisher",
        notes=[attribution(ds), kept_note(ds, retrieved.isoformat()), *override_notes(get)],
        layouts=layouts,
        method={"type": ds.entry.source.kind, "digest": method_digest(ds.entry)},
    )
    return LiveTable(records=records, manifest=m, fetched=time.monotonic(), dashboard=ds.entry.source.browser)


LIVE_MODELS = "live_models.yml"
# The in-memory raw table a live read loads its records into, which the compiled staging model reads. A constant in
# code, never read from live_models.yml: the file must name this same relation (models_for checks), and
# transform_gen compiles the models against it.
LIVE_RAW = "_live_raw_{id}"
_SHA256 = re.compile(r"[0-9a-f]{64}")


def raw_relation(ds_id: str) -> str:
    """The in-memory raw table of a live read of `ds_id`."""
    return LIVE_RAW.replace("{id}", ds_id)


@dataclass(frozen=True)
class LiveProvenance:
    """What every row of a live read carries (hard rule 8): the read's snapshot id and the sha256 of each response.
    Built by live_provenance and checked here, so a sha256 in the snapshot id's place, or the reverse, is refused
    rather than written onto every row."""

    snapshot_id: str
    raw_sha256: tuple[str, ...]

    def __post_init__(self) -> None:
        if not self.snapshot_id or _SHA256.fullmatch(self.snapshot_id):
            raise ValueError(
                f"a live read's snapshot id is never empty or a sha256, not {self.snapshot_id!r}"
            )
        if not self.raw_sha256 or not all(_SHA256.fullmatch(s) for s in self.raw_sha256):
            raise ValueError("a live read's raw sha256s are one or more 64-character hex digests")

    def row_values(self) -> tuple[str, str]:
        """The two provenance columns as dbt's raw plugin writes a stored load's: the snapshot id, then the raw
        sha256s separated by spaces. The one place the list is joined."""
        return self.snapshot_id, " ".join(self.raw_sha256)


class LiveModelsUnavailable(ValueError):
    """The compiled models for a live-only source are missing or were compiled from another contract version."""


@functools.cache
def compiled_models_file() -> dict[str, Any]:
    """live_models.yml, read once per process: the raw relation's name and provenance columns, and every live-only
    source's compiled staging, intermediate and mart."""
    text = resources.files("health_data_registry").joinpath(LIVE_MODELS).read_text(encoding="utf-8")
    return dict(yaml.safe_load(text) or {})


def compiled_models() -> dict[str, Any]:
    return dict(compiled_models_file().get("datasets") or {})


def models_for(ds: Dataset) -> list[dict[str, str]]:
    """The source's compiled models in build order (staging, intermediate, mart), only when they were compiled from
    this exact contract text (its sha256, not only its version) and these raw fields, against the raw relation this
    module loads; refused in plain words otherwise, so an answer never comes from SQL written for another contract.
    The mart's own model contract is checked where the file is made: `make contracts` regenerates the file and CI
    fails on any drift (transform_gen --check)."""
    found = compiled_models().get(ds.id)
    why = None
    if found is None:
        why = "has no compiled models"
    elif compiled_models_file().get("raw_relation") != LIVE_RAW:
        why = "has models compiled against another raw table than this server loads"
    elif str(found.get("contract_version")) != ds.contract.version:
        why = f"has models compiled for contract version {found.get('contract_version')}, not {ds.contract.version}"
    elif ds.contract_sha256 and found.get("contract_sha256") != ds.contract_sha256:
        why = "has models compiled from another text of its contract"
    elif list(found.get("raw_fields") or []) != raw_fields(
        ds.entry, sorted({c.source_field for c in ds.contract.columns})
    ):
        why = "has models compiled for other publisher fields than its contract reads"
    if found is None or why is not None:
        raise LiveModelsUnavailable(
            f"{ds.id} {why}, so it can't be read live until its models are regenerated (make contracts)"
        )
    models = [dict(m) for m in found["models"]]
    names = [m.get("name") for m in models]
    if (
        len(models) != 3
        or names[:2] != [f"stg_{ds.id}", f"int_{ds.id}"]
        or models[2].get("dbt_model") != f"transform/models/marts/{names[2]}.sql"
    ):
        raise LiveModelsUnavailable(
            f"{ds.id}: its compiled models are not staging, intermediate and mart in order"
        )
    return models


def load_live(
    con: duckdb.DuckDBPyConnection,
    ds: Dataset,
    records: list[dict[str, Any]],
    *,
    provenance: LiveProvenance | None = None,
) -> Staged:
    """Load records into an in-memory table named after the dataset, the table every tool reads.

    A live-only source (tier live) runs its compiled dbt models (run_models): the table is its mart. `provenance`
    is the read's snapshot id and its raw sha256s (live_provenance), carried on every row as dbt's raw plugin
    carries a stored load's. A private-store source has no models yet and is staged as before.

    Refuses a file-backed connection: the source's terms forbid keeping a copy (ADR 0009), so this checks the
    connection itself rather than trusting the caller. A table that can't be normalised leaves nothing behind.

    The checks are the lake's, on purpose: an empty required value (a row with no country or year) or a declared
    field that no record carries refuses the whole source for this session, as it would a stored load. Answering
    from the other rows would drop rows from totals without saying so (hard rules 1 and 2); the refusal tells the
    clinician the source is unavailable instead.
    """
    where = con.execute(
        "SELECT path FROM duckdb_databases() WHERE database_name = current_database()"
    ).fetchone()
    if where is None or where[0] is not None:
        raise ValueError(f"{ds.id} is never written to disk: load_live needs an in-memory connection")
    if ds.entry.tier == "live":
        if provenance is None:
            raise ValueError(f"{ds.id}: a live read's rows carry its provenance, and none was given")
        return run_models(con, ds, records, provenance)
    fields = raw_fields(ds.entry, sorted({c.source_field for c in ds.contract.columns}))
    raw = raw_relation(ds.id)
    con.execute("SET max_temp_directory_size = '0B'")  # never spill WHO-derived rows to disk
    try:
        # Inside the try, so a failed insert drops the table too: no restricted row outlives a refusal.
        _raw_table(con, raw, fields, [[r.get(f) for f in fields] for r in records])
        present = {k for r in records for k in r} or None
        return stage_checked(
            con, ds.contract, _q(raw), table=ds.id, temp=True, present=present, entry=ds.entry
        )
    finally:
        con.execute(f"DROP TABLE IF EXISTS {_q(raw)}")


def _raw_table(con: duckdb.DuckDBPyConnection, raw: str, columns: list[str], rows: list[list[Any]]) -> None:
    """A temporary in-memory table named `raw` of text columns, holding `rows` as bound values."""
    q = _q
    con.execute(f"CREATE TEMP TABLE {q(raw)} ({', '.join(q(f) + ' VARCHAR' for f in columns)})")
    if rows:
        marks = ", ".join("?" for _ in columns)
        con.executemany(
            f"INSERT INTO {q(raw)} VALUES ({marks})",  # noqa: S608 - quoted contract identifiers, bound values
            rows,
        )


def live_provenance(manifest: Manifest) -> LiveProvenance:
    """The provenance every row of a live read carries: its snapshot id and its raw sha256s."""
    return LiveProvenance(manifest.snapshot_id, tuple(manifest.raw_sha256))


def _q(ident: str) -> str:
    return '"' + ident.replace('"', '""') + '"'


def run_models(
    con: duckdb.DuckDBPyConnection, ds: Dataset, records: list[dict[str, Any]], provenance: LiveProvenance
) -> Staged:
    """Run a live-only source's compiled models over the records, in memory: raw, then staging (with the lake's
    staging checks), then intermediate (where the contract's quality rules run, as dbt runs them), then the mart,
    kept as the table named after the dataset. Every other relation is dropped, and a refusal leaves nothing.

    The mart's own dbt tests (its row count against intermediate, accepted values on each status column, the
    enforced not-null constraints) do not run here. They hold by the fixture build in CI (`make transform`) and by
    the check that this SQL is dbt's own compiled SQL, which is enough only while each live mart is a projection of
    its intermediate model with no filter or join (ADR 0009's note)."""
    stg, inter, mart = models_for(ds)
    fields = raw_fields(ds.entry, sorted({c.source_field for c in ds.contract.columns}))
    name = raw_relation(ds.id)
    raw = _q(name)
    con.execute("SET max_temp_directory_size = '0B'")  # never spill rows from a restricted source to disk
    columns = [*fields, *compiled_models_file()["provenance_columns"]]
    row_provenance = provenance.row_values()
    try:
        # Inside the try, so a failed insert drops the table too: no restricted row outlives a refusal.
        _raw_table(con, name, columns, [[*(r.get(f) for f in fields), *row_provenance] for r in records])
        present = {k for r in records for k in r} or None
        report = stage_entry(
            con,
            ds.entry,
            ds.contract,
            raw,
            table=stg["name"],
            temp=True,
            present=present,
            compiled=CompiledStaging(stg["sql"]),
        )
        con.execute(f"CREATE TEMP VIEW {_q(inter['name'])} AS {inter['sql']}")
        quality = check_rules(con, ds.contract, inter["name"])  # on intermediate, as dbt runs them
        con.execute(f"CREATE TEMP TABLE {_q(ds.id)} AS {mart['sql']}")
    except Exception:
        con.execute(f"DROP TABLE IF EXISTS {_q(ds.id)}")
        raise
    finally:
        con.execute(f"DROP VIEW IF EXISTS {_q(inter['name'])}")
        con.execute(f"DROP TABLE IF EXISTS {_q(stg['name'])}")
        con.execute(f"DROP TABLE IF EXISTS {raw}")
    return Staged(report, quality)
