"""The snapshot lake: raw bytes kept hash-addressed, one normalised snapshot per dataset version.

Layout under the lake root, partitioned by source and run date. The root is $HDR_LAKE when it is set to a full
path, else a fixed per-user data folder (default_lake): never the folder the tool happens to be started in, so a
lake/ planted in a folder a clinician opens is never read (issue #74).

    raw/<sha256>                         every byte fetched from a publisher, never rewritten (ADR 0005), and
                                         re-hashed whenever it is reused: one whose bytes no longer match its
                                         name is refused (RawObjectCorrupt), never trusted for its name
    datasets/<id>/run_date=<YYYY-MM-DD>/<snapshot_id>/
        data.parquet                     the normalised table, for publishing
        data.duckdb                      the same table, attached read-only by the server
        manifest.json                    provenance: URLs, retrieved_at, sha256s (raw bytes and the two data
                                         files), contract version
    datasets/<id>/LATEST                 the snapshot_id the server reads
    raw_records/<id>/<snapshot_id>.ndjson
                                         the parsed publisher records (every value as published text) that the
                                         dbt staging models in transform/ read; full loads only, never partial
    builds/<build_id>/build.json         a transform build's manifest (build_manifest.py), written by the release
                                         gate when the build passes; builds/LATEST names it until a hold
    fetch_log/source=<id>/run_date=<YYYY-MM-DD>.jsonl
                                         one row per fetch attempt, ok or error: URL, time, status, bytes,
                                         sha256, the error in plain words and its code

A snapshot directory is never overwritten: its id is the fetch time plus a hash of the raw bytes and the
contract and semantic versions, so the same id always means the same inputs. Snapshots written before the
run-date partition (datasets/<id>/<snapshot_id>/) are still read.

The snapshot table is built by the one generic, contract-driven staging step (staging.py), the same
projection the dbt staging models are generated from: rename each publisher field to its column, turn the
codebook's missing codes into NULL, cast to the declared type. Nothing else changes a value. Flag columns are never missing-coded (the registry refuses it): the publisher's flags are kept as
published.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb
import sqlglot
from sqlglot import exp

from health_data_registry.quality import (
    WHOLE_RUN,
    QualityBlocked,
    QualityReport,
    blocked_message,
    expected_ids,
)
from health_data_registry.registry import CatalogEntry, Dataset, Dimension
from health_data_registry.staging import Staged, check_snapshot, write_parquet

_SNAPSHOT_ID = re.compile(r"^\d{8}T\d{6}Z-[0-9a-f]{12}$")
# Manifest fields the read path fills from a hub release; a snapshot's own manifest.json never carries them.
READ_PATH_ONLY = frozenset({"build_id", "build_manifest_sha256"})
APP_NAME = "health-data-registry"
# The data files of a snapshot whose sha256 the manifest records and every read checks.
SNAPSHOT_FILES = ("data.duckdb", "data.parquet")
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RawFetch:
    """One publisher response, as fetched."""

    url: str  # the catalogued address the bytes answer (for a dashboard, the view, never a one-time session URL)
    content: bytes
    sha256: str
    retrieved_at: datetime
    # Where the bytes were actually captured when that differs from ``url`` (a dashboard's data request); kept in
    # the fetch log beside the source URL, never cited.
    capture_url: str | None = None
    # A declared POST (ADR 0021): the method and the sha256 of the exact body sent, beside the URL (hard rule 8).
    # A GET leaves both at their defaults, and nothing about it is recorded differently.
    method: str = "GET"
    request_sha256: str | None = None
    request_index: int | None = None  # which declared body (0-based, in declared order)


@dataclass(frozen=True)
class Manifest:
    dataset: str
    snapshot_id: str
    contract_version: str
    semantic_version: str
    catalog_status: str
    retrieved_at: str
    source_urls: list[str]
    raw_sha256: list[str]
    row_count: int
    licence: str
    redistribution: bool
    partial: bool
    # Where the server read this snapshot from: "lake" (a maintainer's local lake), "hub" (a published release
    # on the open data hub) or "publisher" (fetched from the publisher at run time into the local cache).
    origin: str = "lake"
    release_id: str | None = None
    release_ref: str | None = None  # the immutable hub reference read (release-<run date> tag or commit)
    run_date: str | None = None
    release_contract_version: str | None = None
    release_files: dict[str, str] = field(default_factory=dict)  # path in the release -> sha256
    # The transform build the release carries (build_manifest.py): its id and the sha256 of its build.json.
    build_id: str | None = None
    build_manifest_sha256: str | None = None
    notes: list[str] = field(default_factory=list)  # plain-words notes shown with every answer
    quality: dict[str, Any] = field(
        default_factory=dict
    )  # the release's data-test results (publish.quality_section)
    # The staging run: layout version, rows, and codes the contract doesn't list (staging.py).
    silver: dict[str, Any] = field(default_factory=dict)
    # Dashboard sources: the sha256 of each worksheet's column list read ("<view>/<worksheet>" -> sha256), so a
    # redesign is visible in provenance as well as stopping the load.
    layouts: dict[str, str] = field(default_factory=dict)
    # Lake snapshots: the sha256 of each data file (SNAPSHOT_FILES). The server checks data.duckdb when it connects;
    # export-public checks both before publishing (hub.verify_lake_snapshot).
    files: dict[str, str] = field(default_factory=dict)
    # How the records were read (ADR 0003, ADR 0016): the adapter type and the sha256 of its config and extensions
    # (adapters.method_digest), part of the snapshot's identity; and any archive member read, with its own sha256.
    method: dict[str, Any] = field(default_factory=dict)
    # The sha256 of the contract file the snapshot was built with (registry.Dataset.contract_sha256): the exact
    # text a maintainer's compatibility decision names. None on snapshots made before it was recorded.
    contract_sha256: str | None = None
    # How current the copy is (ADR 0022 section 2, currency.observe): the latest period it holds, overall and per
    # place that lags, and the publisher's own latest period where it states one. Empty on snapshots made before
    # it was recorded; the read path works it out for those.
    currency: dict[str, Any] = field(default_factory=dict)

    @staticmethod
    def read(path: Path) -> Manifest:
        """Raises ValueError (never TypeError) when manifest.json is not a manifest, so every caller that holds on
        an unreadable snapshot holds on a damaged one too."""
        doc = json.loads(path.read_text(encoding="utf-8"))
        try:
            return Manifest(**doc)
        except TypeError as e:  # a JSON list, or a missing or unknown key
            raise ValueError(f"{path} is not a snapshot manifest") from e


def run_date_of(snapshot_id: str) -> str:
    """The run date partition of a snapshot id (20261124T120000Z-... -> 2026-11-24)."""
    return f"{snapshot_id[0:4]}-{snapshot_id[4:6]}-{snapshot_id[6:8]}"


def snapshot_dir(lake: Path, dataset_id: str, snapshot_id: str) -> Path:
    """Where a snapshot lives: datasets/<id>/run_date=<date>/<snapshot_id>, or the older unpartitioned path."""
    base = lake / "datasets" / dataset_id
    new = base / f"run_date={run_date_of(snapshot_id)}" / snapshot_id
    old = base / snapshot_id
    return old if old.is_dir() and not new.is_dir() else new


class FetchLog:
    """Append-only log of fetch attempts: fetch_log/source=<id>/run_date=<YYYY-MM-DD>.jsonl, one row each."""

    def __init__(self, lake: Path, source: str) -> None:
        self.lake = lake
        self.source = source

    def path(self, when: datetime) -> Path:
        return (
            self.lake
            / "fetch_log"
            / f"source={self.source}"
            / f"run_date={when.astimezone(UTC):%Y-%m-%d}.jsonl"
        )

    def record(
        self,
        url: str,
        *,
        ok: bool,
        when: datetime,
        http_status: int | None = None,
        size: int | None = None,
        sha256: str | None = None,
        error: str | None = None,
        note: str | None = None,
        capture_url: str | None = None,
        method: str = "GET",
        request_sha256: str | None = None,
        request_index: int | None = None,
        redirected_to: str | None = None,
        code: str | None = None,
    ) -> dict[str, Any]:
        """Append one attempt. ``note`` records an access-policy decision on it (e.g. a robots.txt override).
        ``code`` is the refusal's code for programs (fetch.FetchRefused.code, e.g. ``robots_disallowed``), kept on
        an error row so the access audit (access_audit.py) tells a policy exclusion from a timeout without reading
        the wording.

        ``redirected_to`` is where a redirect pointed, for a source whose type checks and follows each hop itself
        (a resolved link, a listing; crawl.fetcher). Without ``error`` the row is ``redirected``: the type went on
        to ask for that address. With ``error`` it stays an ``error`` row naming why the hop was not followed. It is
        stored as given, so the caller removes any key first (access.redact_url, which strips credentials in the
        userinfo, the fragment and known query names, but not a secret in a path segment).
        """
        if redirected_to is not None and (ok or not redirected_to):
            raise ValueError(
                "redirected_to names where a redirect pointed: a non-empty address on a row that is not ok"
            )
        row = {
            "source": self.source,
            "url": url,
            "attempted_at": when.astimezone(UTC).isoformat(),
            "status": "ok" if ok else ("redirected" if redirected_to and not error else "error"),
            "http_status": http_status,
            "bytes": size,
            "sha256": sha256,
            "error": None
            if ok or (redirected_to and not error)
            else (error or "the fetch failed for an unknown reason"),
            **({"redirected_to": redirected_to} if redirected_to else {}),
            **({"code": code} if code and not ok else {}),
            **({"note": note} if note else {}),
            **({"capture_url": capture_url} if capture_url else {}),
            # A POST names its method and body (ADR 0021); a GET's row is unchanged.
            **(
                {"method": method, "request_index": request_index, "request_sha256": request_sha256}
                if method != "GET"
                else {}
            ),
        }
        target = self.path(when)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")
        return row


def read_fetch_log(lake: Path, source: str) -> list[dict[str, Any]]:
    """Every logged fetch attempt for one source, oldest run date first."""
    rows: list[dict[str, Any]] = []
    for p in sorted((lake / "fetch_log" / f"source={source}").glob("run_date=*.jsonl")):
        rows += [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]
    return rows


def default_lake() -> Path:
    """The per-user data folder the lake lives in when HDR_LAKE is not set (platformdirs' user_data_dir layout).

    Linux and other Unix: $XDG_DATA_HOME/health-data-registry/lake (when $XDG_DATA_HOME is a full path), else
    ~/.local/share/health-data-registry/lake. macOS: ~/Library/Application Support/health-data-registry/lake.
    Windows: %LOCALAPPDATA%\\health-data-registry\\lake.
    """
    home = Path.home()
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA", "")
        base = Path(local) if local and Path(local).is_absolute() else home / "AppData" / "Local"
    elif sys.platform == "darwin":
        base = home / "Library" / "Application Support"
    else:
        xdg = os.environ.get("XDG_DATA_HOME", "")
        base = Path(xdg) if xdg and Path(xdg).is_absolute() else home / ".local" / "share"
    return base / APP_NAME / "lake"


def lake_root() -> Path:
    """$HDR_LAKE when it is a full path, else default_lake(); never a path relative to the working folder.

    A relative HDR_LAKE (such as "lake") would read whatever folder the tool is started in, so it is ignored with
    a warning in the log, as other mistyped settings are, and the per-user folder is used instead.
    """
    env = os.environ.get("HDR_LAKE", "").strip()
    if env:
        path = Path(env).expanduser()
        if path.is_absolute():
            return path.resolve()
        logger.warning("HDR_LAKE=%r is not a full path; using %s instead", env, default_lake())
    return default_lake()


def sha256_file(path: Path) -> str:
    # hashlib.file_digest reads in chunks itself; a hand-written read loop gave mutmut a mutant that never ends.
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _q(ident: str) -> str:
    return '"' + ident.replace('"', '""') + '"'


def _lit(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


_EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()
_SHA256_NAME = re.compile(r"[0-9a-f]{64}")


class RawObjectCorrupt(ValueError):
    """A stored raw object no longer hashes to its name (or is gone), so the sha256 it would carry is false."""


def raw_problem(lake: Path, sha256: str) -> str | None:
    """Why the stored raw object `raw/<sha256>` can't be trusted, in plain words; None when its bytes hash to its
    name. Re-hashes the stored file every time: a name is never taken on trust (issue #269). A name that is not a
    sha256 is reported as such and never used as a path."""
    if not _SHA256_NAME.fullmatch(sha256):
        return (
            f"the snapshot cites {sha256[:80]!r} as a raw file, which is not a sha256, so its manifest.json is "
            "damaged. Refresh the source again to rebuild the snapshot"
        )
    path = lake / "raw" / sha256
    if path.is_symlink():
        return (
            f"the raw file raw/{sha256} is a link to another file, not the stored bytes, and a link is never trusted "
            "for its name. Replace it with the file itself from the private raw archive"
        )
    if not path.is_file():
        return (
            f"the raw file raw/{sha256} is missing from the lake at {lake}, so the sha256 its snapshot cites "
            "can't be checked. Restore it from the private raw archive, or refresh the source again"
        )
    try:
        got = sha256_file(path)
    except OSError as e:
        return (
            f"the raw file raw/{sha256} can't be read ({e.strerror or 'a read error'}). Check the lake's file "
            "permissions, or restore it from the private raw archive"
        )
    if got != sha256:
        return (
            f"the raw file raw/{sha256} no longer holds the bytes it is named for (they hash to {got[:12]}...), so "
            "it may have been edited or cut short. Restore it from the private raw archive, or delete it and "
            "refresh the source again"
        )
    return None


def raw_problems(lake: Path, sha256s: Sequence[str]) -> list[str]:
    """Every raw object of `sha256s` that does not hash to its name, each in plain words (raw_problem)."""
    return [why for sha in dict.fromkeys(sha256s) if (why := raw_problem(lake, sha))]


def verify_raw(lake: Path, sha256s: Sequence[str]) -> None:
    """Refuse, with RawObjectCorrupt, when any raw object named in `sha256s` does not hash to its name."""
    problems = raw_problems(lake, sha256s)
    if problems:
        raise RawObjectCorrupt("; ".join(problems))


def write_raw(lake: Path, fetches: Sequence[RawFetch]) -> None:
    """Keep each fetch's bytes at raw/<sha256>. An object already stored is re-hashed whenever it is reused (a
    refresh that streamed the page earlier hands over empty content), and one whose bytes no longer match its name
    is refused with RawObjectCorrupt: it is never trusted for its name alone."""
    raw = lake / "raw"
    raw.mkdir(parents=True, exist_ok=True)
    for f in fetches:
        if not _SHA256_NAME.fullmatch(f.sha256):  # checked before it becomes a path, even with empty content
            raise ValueError(f"the fetch of {f.url} carries {f.sha256[:80]!r}, which is not a sha256")
        target = raw / f.sha256
        if f.content and hashlib.sha256(f.content).hexdigest() != f.sha256:
            raise ValueError(f"sha256 mismatch for {f.url}")
        if target.exists() or target.is_symlink():
            verify_raw(lake, [f.sha256])  # reused (or streamed earlier): the stored bytes must still match
            continue
        if not f.content and f.sha256 != _EMPTY_SHA256:
            verify_raw(lake, [f.sha256])  # streamed earlier, but gone since: refused in plain words
        tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        try:
            tmp.write_bytes(f.content)
            os.replace(tmp, target)
        finally:
            tmp.unlink(missing_ok=True)


def request_provenance(fetches: Sequence[RawFetch]) -> list[dict[str, str | int | None]]:
    """For a source read with a declared POST (ADR 0021): each fetch's URL, method, body index, body sha256 and
    response sha256, in the order of the manifest's source_urls, since the URL alone no longer says what was asked. Empty
    for a GET source, so its manifest is as it was."""
    if all(f.method == "GET" for f in fetches):
        return []
    return [
        {
            "url": f.url,
            "method": f.method,
            "request_index": f.request_index,
            "request_sha256": f.request_sha256,
            "sha256": f.sha256,
        }
        for f in fetches
    ]


# The keys a manifest's method holds of its own: the adapter type, its method digest (part of the snapshot's identity)
# and a declared request's provenance. A page's provenance (resolved_from, an archive member) sits beside them.
METHOD_KEYS = frozenset({"type", "digest", "requests"})


class ProvenanceClash(ValueError):
    """A page's provenance names one of METHOD_KEYS: a fixed defect in the adapter or its config, so every retry
    fails the same way. The message is for the maintainer; a live read's refusal says it in clinical words."""

    code = "method_provenance_clash"


def refuse_method_keys(entry: CatalogEntry, provenance: Mapping[str, Any] | None) -> None:
    """Refuse a page's provenance that names one of METHOD_KEYS. The crawl and the live read call it on each page
    as it arrives, so a clash stops the read at its first page, not after every page has been fetched (#641)."""
    clash = sorted(METHOD_KEYS & set(provenance or {}))
    if clash:
        raise ProvenanceClash(
            f"{entry.id}: a page's provenance names {', '.join(clash)}, which the manifest's method keeps for its "
            "own adapter type, digest and request provenance, so it is refused rather than written over them"
        )


def method_record(entry: CatalogEntry, provenance: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """A manifest's method (hard rule 8): the adapter type and method digest, then the page provenance the adapter
    gave. A provenance key that would replace one of METHOD_KEYS is refused, never written over them (#641)."""
    from health_data_registry.adapters import method_digest

    refuse_method_keys(entry, provenance)
    return {"type": entry.source.kind, "digest": method_digest(entry), **(provenance or {})}


def build_snapshot(
    lake: Path,
    ds: Dataset,
    fetches: Sequence[RawFetch],
    records_files: Sequence[Path],
    *,
    partial: bool = False,
    layouts: dict[str, str] | None = None,
    notes: Sequence[str] = (),
    provenance: dict[str, str] | None = None,
    robots_overrides: Sequence[str] = (),
) -> Manifest:
    """Normalise newline-delimited JSON record files (publisher field names, raw values) into a snapshot.

    The snapshot id hashes the raw bytes, the contract and semantic versions, ``partial`` and the method digest
    (the adapter type, its config and its extensions), so one id always means the same inputs read the same way:
    a config-only change builds a new snapshot instead of returning the old parse.
    """
    from health_data_registry.staging import raw_fields, stage_entry

    if not fetches:
        raise ValueError("a snapshot needs at least one fetch")
    method = method_record(ds.entry, provenance)  # refused before anything is written
    write_raw(lake, fetches)
    retrieved = max(f.retrieved_at for f in fetches).astimezone(UTC)
    requests = request_provenance(fetches)
    if requests:
        method["requests"] = requests
    inputs = (
        "".join(f.sha256 for f in fetches)
        + f"|{ds.contract.version}|{ds.semantic.version}|{partial}|{method['digest']}"
    )
    digest = hashlib.sha256(inputs.encode()).hexdigest()[:12]
    snapshot_id = f"{retrieved:%Y%m%dT%H%M%SZ}-{digest}"
    out = snapshot_dir(lake, ds.id, snapshot_id)

    def keep() -> None:
        if not partial and ds.entry.licence.redistribution:
            meta = load_metadata(ds, snapshot_id, fetches, robots_overrides=robots_overrides)
            keep_raw_records(lake, ds, snapshot_id, records_files, meta)

    if (out / "manifest.json").is_file():  # the same inputs were snapshotted already: never overwrite
        keep()  # a load kept before its metadata was recorded gets it now
        existing = Manifest.read(out / "manifest.json")
        # The stored verdict may be missing (a snapshot from before the rules) or stale (rules edited since):
        # the contract's current rules run again on the kept file, which is never rewritten.
        # The caller gets that fresh verdict too, so a refresh never reports a stale record (the file on disk keeps
        # the one written at build time).
        judged = replace(existing, quality=judge_snapshot(out, ds))
        _promote(lake, ds, judged)
        return judged
    tmp = Path(tempfile.mkdtemp(prefix=f".{ds.id}-", dir=lake))
    try:
        sources = raw_fields(ds.entry, sorted({c.source_field for c in ds.contract.columns}))
        cols = "{" + ", ".join(f"{_lit(s)}: 'VARCHAR'" for s in sources) + "}"
        files = "[" + ", ".join(_lit(str(p)) for p in records_files) + "]"
        con = duckdb.connect(str(tmp / "data.duckdb"))
        try:
            raw = f"read_json({files}, format='newline_delimited', columns={cols})"
            # A full load must carry every declared field: read_json fills a missing one with NULL, so a renamed
            # publisher field would otherwise load as an all-empty column. A partial sample is not checked.
            report = stage_entry(
                con,
                ds.entry,
                ds.contract,
                raw,
                table=ds.id,
                present=None if partial else fields_in(con, files),
            )
            write_parquet(con, ds.contract, ds.id, str(tmp / "data.parquet"))
        finally:
            con.close()
        # The contract's rules run only after the file is closed for writing, on a read-only connection.
        staged = Staged(report, check_snapshot(str(tmp / "data.duckdb"), ds.contract, ds.id))
        currency = observed_currency(tmp / "data.duckdb", ds)
        manifest = Manifest(
            dataset=ds.id,
            snapshot_id=snapshot_id,
            contract_version=ds.contract.version,
            contract_sha256=ds.contract_sha256 or None,
            semantic_version=ds.semantic.version,
            catalog_status=ds.entry.status,
            retrieved_at=retrieved.isoformat(),
            source_urls=[f.url for f in fetches],
            raw_sha256=[f.sha256 for f in fetches],
            row_count=staged.staging.row_count,
            licence=ds.entry.licence.id,
            redistribution=ds.entry.licence.redistribution,
            partial=partial,
            layouts=dict(layouts or {}),
            method=method,
            notes=[*notes, *staged.notes()],
            quality=staged.quality.as_dict(),
            silver=staged.staging.as_dict(),
            files={name: sha256_file(tmp / name) for name in SNAPSHOT_FILES},
            currency=currency,
        )
        stored = {k: v for k, v in asdict(manifest).items() if k not in READ_PATH_ONLY}
        (tmp / "manifest.json").write_text(json.dumps(stored, indent=2) + "\n", encoding="utf-8")
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp.replace(out)
    finally:
        if tmp.exists():
            shutil.rmtree(tmp, ignore_errors=True)
    keep()
    _promote(lake, ds, manifest)

    return manifest


def observed_currency(db: Path, ds: Dataset) -> dict[str, Any]:
    """The copy's data_through (currency.observe), read on a read-only connection to the file just built; empty,
    never a guess, when it can't be read."""
    con = duckdb.connect(str(db), read_only=True)
    try:
        return observe(ds, lambda sql: con.execute(sql).fetchall())
    except duckdb.Error:
        return {}
    finally:
        con.close()


def load_metadata(
    ds: Dataset, snapshot_id: str, fetches: Sequence[RawFetch], *, robots_overrides: Sequence[str] = ()
) -> dict[str, Any]:
    """What one raw load carries beside its records: how it was loaded and every fetch behind it."""
    return {
        "dataset": ds.id,
        "snapshot_id": snapshot_id,
        "load": ds.contract.raw_load.mode,
        "raw_contract_version": ds.contract.version,
        "fetches": [
            {
                "url": f.url,
                # direct: the publisher's own address; browser: captured from a dashboard's data request.
                "route": "browser" if f.capture_url else "direct",
                "capture_url": f.capture_url,
                "retrieved_at": f.retrieved_at.astimezone(UTC).isoformat(),
                "sha256": f.sha256,
                # A declared POST (ADR 0021): which request these records answer, beside them in the raw layer. A
                # GET's entry is as it was.
                **(
                    {"method": f.method, "request_index": f.request_index, "request_sha256": f.request_sha256}
                    if f.method != "GET"
                    else {}
                ),
            }
            for f in fetches
        ],
        "robots_overrides": list(dict.fromkeys(robots_overrides)),
    }


def fields_in(con: duckdb.DuckDBPyConnection, files: str) -> set[str] | None:
    """Every field name in a load's records (`files` is a SQL list of paths), or None when it has no records."""
    rows = con.execute(
        f"SELECT DISTINCT unnest(json_keys(json)) FROM read_ndjson_objects({files})"  # noqa: S608 - quoted paths
    ).fetchall()
    return {str(r[0]) for r in rows} or None


def keep_raw_records(
    lake: Path,
    ds: Dataset,
    snapshot_id: str,
    records_files: Sequence[Path],
    metadata: Mapping[str, Any] | None = None,
) -> Path:
    """Keep one full load's parsed records where the dbt staging models read them, with its metadata beside them.

    Raw is append-only: a load is written once under its snapshot id and never rewritten or deleted. The records
    are written first and the metadata last, so metadata exists only for a complete load; a load kept before it
    had metadata gets it on the next run with the same snapshot id (the metadata itself is never rewritten).
    Refuses a source whose licence forbids keeping a copy (ADR 0009), whatever the caller checked. A failed copy
    leaves no temporary file behind.
    """
    if not ds.entry.licence.redistribution:
        raise ValueError(
            f"{ds.id}: its licence forbids keeping a copy, so its records are never kept on disk"
        )
    target = lake / "raw_records" / ds.id / f"{snapshot_id}.ndjson"
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.is_file():
        tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        try:
            with tmp.open("wb") as out:
                for p in records_files:
                    with p.open("rb") as fh:
                        shutil.copyfileobj(fh, out)
            os.replace(tmp, target)
        finally:
            tmp.unlink(missing_ok=True)
    meta = target.with_name(f"{snapshot_id}.meta.json")
    if metadata is not None and not meta.is_file():
        tmp_meta = meta.with_name(f".{meta.name}.{os.getpid()}.tmp")
        try:
            tmp_meta.write_text(json.dumps(dict(metadata), indent=2, sort_keys=True) + "\n", encoding="utf-8")
            os.replace(tmp_meta, meta)
        finally:
            tmp_meta.unlink(missing_ok=True)
    return target


def judge_snapshot(snapshot: Path, ds: Dataset) -> dict[str, Any]:
    """The contract's current quality rules, run again read-only on a kept snapshot's data.duckdb, as a manifest's
    `quality` record. Promotion and export-public decide from this, never from the record stored at build time,
    which a snapshot from before the rules lacks and which a later rule edit leaves stale. A file that is missing
    or can't be opened is a check that could not run, so it blocks (fail closed)."""
    db = snapshot / "data.duckdb"
    try:
        if not db.is_file():
            raise FileNotFoundError(f"{db.name} is missing from the snapshot")
        return check_snapshot(str(db), ds.contract, ds.id).as_dict()
    except (OSError, duckdb.Error) as e:
        error = {"test": WHOLE_RUN, "error": (str(e).splitlines() or [type(e).__name__])[0]}
        return QualityReport((), (error,), expected_ids(ds.contract)).as_dict()


def _promote(lake: Path, ds: Dataset, manifest: Manifest) -> None:
    """Point LATEST at a new snapshot, unless a contract rule blocks it (an error-severity failure or a rule that
    could not run): then the snapshot and its raw records stay on disk for inspection, LATEST keeps naming the
    copy before it, and QualityBlocked says why. A partial development sample is never published, so its rules
    are reported as caveats only. A check of the contract's that has no result never ran, so it blocks too."""
    reason = (
        None
        if manifest.partial
        else blocked_message(ds.id, manifest.quality, expected=expected_ids(ds.contract))
    )
    if reason:
        raise QualityBlocked(reason)
    _point_latest(lake, ds.id, manifest.snapshot_id)


def _point_latest(lake: Path, dataset_id: str, snapshot_id: str) -> None:
    """Swap LATEST in one step (write a temporary file, then os.replace), so a crash never leaves it empty."""
    latest = lake / "datasets" / dataset_id / "LATEST"
    tmp = latest.with_name(f".LATEST.{os.getpid()}.tmp")
    tmp.write_text(snapshot_id + "\n", encoding="utf-8")
    os.replace(tmp, latest)


def latest_snapshot(lake: Path, dataset_id: str) -> tuple[Path, Manifest] | None:
    base = lake / "datasets" / dataset_id
    pointer = base / "LATEST"
    if not pointer.is_file():
        return None
    sid = pointer.read_text(encoding="utf-8").strip()
    if not _SNAPSHOT_ID.fullmatch(sid):
        raise ValueError(f"{pointer}: not a snapshot id")
    path = snapshot_dir(lake, dataset_id, sid)
    return path, Manifest.read(path / "manifest.json")


def write_ndjson(path: Path, records: Sequence[dict[str, Any]]) -> None:
    with path.open("w", encoding="utf-8") as fh:
        for r in records:
            fh.write(json.dumps({k: (None if v is None else str(v)) for k, v in r.items()}) + "\n")


# ------------------------------------------------------------------------------------------------- currency
# How current a copy is (ADR 0022 sections 2 and 4, #775): `data_through` is read from the copy's own rows through
# the semantic model's time dimensions (an exact structural fact of the copy), overall and per place whose latest
# period is earlier; recorded in the manifest's `currency` key at load, worked out on read for a copy without it.
# `publisher_through` is the publisher's own stated latest period, with where it came from; None otherwise, never
# worked out from the copy, the cadence or the date. Answers never volunteer either: describe_dataset and
# get_provenance show them, and helpers.py's answer rule gives the two-date sentence only when asked.

# Coarsest first: a period is its year (or season), then its week within it.
_GRAIN_ORDER = ("year", "season", "school_year", "survey_cycle", "week", "period_end")
# The places listed as lagging, at most: the rest are counted.
LAGGING_SHOWN = 12

Run = Callable[[str], Sequence[Sequence[Any]]]


def period_dimensions(ds: Dataset) -> list[Dimension]:
    """The time dimensions that make one period, coarsest first (a weekly source's year, then its week)."""
    times = [d for d in ds.semantic.dimensions if d.type == "time"]
    ranked = sorted(
        times, key=lambda d: _GRAIN_ORDER.index(d.grain) if d.grain in _GRAIN_ORDER else len(_GRAIN_ORDER)
    )
    seen: set[str] = set()
    out = []
    for d in ranked:
        if d.column not in seen:
            seen.add(d.column)
            out.append(d)
    return out


def _place_dimension(ds: Dataset) -> Dimension | None:
    dims = {d.name: d for d in ds.semantic.dimensions}
    for s in ds.semantic.series:
        if s.location_dimension and s.location_dimension in dims:
            return dims[s.location_dimension]
    return None


def period_words(dims: Sequence[Dimension], values: Sequence[Any]) -> str:
    """A period in words: '2026' for a year, 'season 2025-26, week 2026-01-03' for two parts."""
    if len(values) == 1:
        return str(values[0])
    return ", ".join(f"{d.name.replace('_', ' ')} {v}" for d, v in zip(dims, values, strict=True))


def observe(ds: Dataset, run: Run, table: str | None = None) -> dict[str, Any]:
    """The copy's data_through, overall and for each place whose latest period is earlier, from `run` (one query
    over the dataset's table, returning rows). Empty when the model declares no time dimension."""
    dims = period_dimensions(ds)
    if not dims:
        return {}
    cols = [exp.column(d.column, quoted=True) for d in dims]
    key = exp.Array(expressions=cols)
    source = exp.to_identifier(table or ds.id, quoted=True)
    has = exp.and_(*(c.is_(exp.null()).not_() for c in cols))
    top = run(sqlglot.select(exp.Max(this=key)).from_(source).where(has).sql("duckdb"))
    latest = top[0][0] if top and top[0] and top[0][0] is not None else None
    if latest is None:
        return {}
    out: dict[str, Any] = {
        "data_through": period_words(dims, latest),
        "period_columns": [d.column for d in dims],
        "lagging_places": {},
        "lagging_more": 0,
    }
    place = _place_dimension(ds)
    if place is not None:
        pcol = exp.column(place.column, quoted=True)
        q = (
            sqlglot.select(pcol, exp.Max(this=key).as_("through"))
            .from_(source)
            .where(exp.and_(has, pcol.is_(exp.null()).not_()))
            .group_by(pcol)
            .order_by(pcol)
        )
        behind = [(str(p), t) for p, t in run(q.sql("duckdb")) if t is not None and list(t) != list(latest)]
        out["lagging_places"] = {p: period_words(dims, t) for p, t in behind[:LAGGING_SHOWN]}
        out["lagging_more"] = max(0, len(behind) - LAGGING_SHOWN)
        out["place_column"] = place.column
    out["publisher_through"] = None
    return out


def currency_lines(ds: Dataset, cur: Mapping[str, Any]) -> list[str]:
    """The How current lines describe_dataset and get_provenance show (ADR 0022 section 4): the registry's latest
    period, the places behind it, and the publisher's own latest period where it states one."""
    if not cur.get("data_through"):
        return [f"The registry's copy of {ds.entry.title} has no dated rows to say how current it is."]
    lines = [f"The registry's copy runs through {cur['data_through']}."]
    lag = cur.get("lagging_places") or {}
    if lag:
        more = int(cur.get("lagging_more") or 0)
        lines.append(
            "Places whose latest period is earlier: "
            + "; ".join(f"{p} through {t}" for p, t in lag.items())
            + (f"; and {more} more" if more else "")
            + "."
        )
    pub = cur.get("publisher_through")
    if isinstance(pub, Mapping) and pub.get("value"):
        lines.append(
            f"{ds.entry.publisher} has published data through {pub['value']} (as {pub.get('from')} states)."
        )
    else:
        lines.append(
            f"{ds.entry.publisher}'s own latest period isn't recorded here; its page has it: {ds.entry.source.landing_url}"
        )
    return lines
