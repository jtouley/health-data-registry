"""The snapshot lake: raw bytes kept hash-addressed, one normalised snapshot per dataset version.

Layout under the lake root, partitioned by source and run date. The root is $HDR_LAKE when it is set to a full
path, else a fixed per-user data folder (default_lake): never the folder the tool happens to be started in, so a
lake/ planted in a folder a clinician opens is never read (issue #74).

    raw/<sha256>                         every byte fetched from a publisher, never rewritten (ADR 0005), and
                                         re-hashed whenever it is reused: one whose bytes no longer match its
                                         name is refused (RawObjectCorrupt), never trusted for its name
    raw/.flagged/<sha256>.<UTC time>     such a file, moved aside and kept when a fetch had the right bytes in
                                         hand to write in its place; it is not a raw object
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
    landing/<id>/<load>.json             one load's manifest of what arrived (landing.py), kept whatever a parse or a
                                         check then finds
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
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb

from health_data_registry.quality import (
    WHOLE_RUN,
    PersonLevelFlagged,
    QualityBlocked,
    QualityReport,
    Rule,
    blocked_message,
    expected_ids,
    key_rules,
    person_level_message,
    rules_for,
    unlisted_label_rules,
)
from health_data_registry.registry import CatalogEntry, Dataset
from health_data_registry.sql_quoting import quote_ident
from health_data_registry.staging import Staged, StagingReport, check_snapshot, write_parquet

_SNAPSHOT_ID = re.compile(r"^\d{8}T\d{6}Z-[0-9a-f]{12}$")
# Manifest fields the read path fills from a hub release; a snapshot's own manifest.json never carries them.
READ_PATH_ONLY = frozenset({"build_id", "build_manifest_sha256", "release_commit"})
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
    # A large file left on disk (lake/raw/<sha256>) for a type that parses it in chunks; ``content`` is then empty.
    path: Path | None = field(default=None, compare=False)
    # The publisher's validators, for asking again only if the file changed (ingest.py); never in a manifest.
    etag: str | None = field(default=None, compare=False)
    last_modified: str | None = field(default=None, compare=False)


# How a load that holds pages of an earlier try was read, when its version couldn't be checked after them: kept in
# the manifest and given by get_provenance, never said beside an answer (query.py).
UNCONFIRMED_NOTE = (
    "Part of this load was read on an earlier try of the same job, and the publisher's last-change time couldn't be "
    "read after it."
)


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
    # The full commit id release_ref named when it was read (a Hub tag can be moved; #6); None for a lake, a live
    # read or a local release directory.
    release_commit: str | None = None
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
    # The snapshot this one was rebuilt from, out of that load's saved bytes with nothing fetched
    # (crawl.rebuild_dataset); None for a load that was fetched.
    rebuilt_from: str | None = None
    # Why the row guard reads this load as one row per person ("" when it doesn't): what tagging and masking on
    # read will use. A flagged load is stored and never made LATEST (ADR 0029).
    person_level: str = ""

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


# The folders a load writes its pages into while it is read (crawl._refresh): inside the lake, so large files land on
# the lake's disk, removed when the load ends, and never counted among the lake's files.
PAGES_SCRATCH = ".pages-"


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
            "it may have been edited or cut short. Refresh the source again: if the publisher sends the same file, "
            "this copy is kept under raw/.flagged and the file is written again. Otherwise restore it from the "
            "private raw archive"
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


def set_aside_bad(target: Path) -> bool:
    """Move a raw file whose bytes don't match its name to raw/.flagged/, where it is kept; False when ``target``
    is anything else (a link, a missing or unreadable file, or intact), which stays where it is."""
    try:
        if target.is_symlink() or not target.is_file() or sha256_file(target) == target.name:
            return False
    except OSError:
        return False
    flagged = target.parent / ".flagged" / f"{target.name}.{datetime.now(UTC):%Y%m%dT%H%M%S.%fZ}"
    flagged.parent.mkdir(exist_ok=True)
    target.rename(flagged)
    logger.warning(
        "raw/%s did not hold the bytes it is named for; kept as raw/.flagged/%s and written again",
        target.name,
        flagged.name,
    )
    return True


def write_raw(lake: Path, fetches: Sequence[RawFetch]) -> None:
    """Keep each fetch's bytes at raw/<sha256>. An object already stored is re-hashed whenever it is reused (a
    refresh that streamed the page earlier hands over empty content): it is never trusted for its name alone. One
    whose bytes no longer match is moved aside and written again when this fetch holds the right bytes, and is
    refused with RawObjectCorrupt when it doesn't."""
    raw = lake / "raw"
    raw.mkdir(parents=True, exist_ok=True)
    for f in fetches:
        if not _SHA256_NAME.fullmatch(f.sha256):  # checked before it becomes a path, even with empty content
            raise ValueError(f"the fetch of {f.url} carries {f.sha256[:80]!r}, which is not a sha256")
        target = raw / f.sha256
        if f.content and hashlib.sha256(f.content).hexdigest() != f.sha256:
            raise ValueError(f"sha256 mismatch for {f.url}")
        in_hand = bool(f.content) or f.sha256 == _EMPTY_SHA256  # checked against the sha256 above
        if (target.exists() or target.is_symlink()) and not (in_hand and set_aside_bad(target)):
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
    rebuilt_from: str | None = None,
    rejected: Sequence[Mapping[str, str]] = (),
    unread: int = 0,
    person_level: str = "",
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
            kept = keep_raw_records(lake, ds, snapshot_id, records_files, meta)
            if rejected:  # beside the load, and no *.ndjson, so it is never read as one
                lines = "".join(json.dumps(dict(r)) + "\n" for r in rejected)
                kept.with_name(f"{snapshot_id}.rejected.jsonl").write_text(lines, encoding="utf-8")

    if (out / "manifest.json").is_file():  # the same inputs were snapshotted already: never overwrite
        keep()  # a load kept before its metadata was recorded gets it now
        existing = Manifest.read(out / "manifest.json")
        # The stored verdict may be missing (a snapshot from before the rules) or stale (rules edited since):
        # the contract's current rules run again on the kept file, which is never rewritten.
        # The caller gets that fresh verdict too, so a refresh never reports a stale record (the file on disk keeps
        # the one written at build time).
        judged = replace(
            existing,
            quality=judge_snapshot(out, ds),
            person_level=_first(person_level, existing.person_level),
        )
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
            present = None if partial else fields_in(con, files)
            report = stage_entry(
                con, ds.entry, ds.contract, raw, table=ds.id, present=present, flag_person_level=True
            )
            write_parquet(con, ds.contract, ds.id, str(tmp / "data.parquet"))
        finally:
            con.close()
        # The contract's rules run only after the file is closed for writing, on a read-only connection.
        staged = Staged(report, _checked(tmp / "data.duckdb", ds))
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
            person_level=_first(person_level, staged.staging.person_level),
            rebuilt_from=rebuilt_from,
            notes=[
                *notes,
                *_rejected_note(max(unread, len(rejected))),
                *_changes(lake, ds, report, present),
                *staged.notes(),
            ],
            quality=staged.quality.as_dict(),
            silver={**staged.staging.as_dict(), **({"fields": sorted(present)} if present else {})},
            files={name: sha256_file(tmp / name) for name in SNAPSHOT_FILES},
        )
        (tmp / "manifest.json").write_text(_manifest_text(manifest), encoding="utf-8")
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp.replace(out)
    finally:
        if tmp.exists():
            shutil.rmtree(tmp, ignore_errors=True)
    keep()
    _promote(lake, ds, manifest)

    return manifest


def _first(*reasons: str) -> str:
    """The first of these person-level reasons that says anything, or ""."""
    return next((r for r in reasons if r), "")


def _manifest_text(manifest: Manifest) -> str:
    """manifest.json's text. Only a flagged load carries ``person_level``: any other is written as before."""
    left_out = READ_PATH_ONLY if manifest.person_level else (*READ_PATH_ONLY, "person_level")
    return json.dumps({k: v for k, v in asdict(manifest).items() if k not in left_out}, indent=2) + "\n"


def _rejected_note(unread: int) -> list[str]:
    if not unread:
        return []
    return [
        f"{unread:,} record(s) the publisher sent couldn't be read and aren't in these figures; the publisher's "
        "file is kept as sent, with where each one is and why."
    ]


def _changes(lake: Path, ds: Dataset, report: StagingReport, present: set[str] | None) -> list[str]:
    """What differs from the copy before this full load: far fewer rows (the configured fraction, ingestion.yaml)
    or a field the publisher didn't send then. Fields are compared only between copies read the same way: when our own
    way of reading the source changed, a field new to the copy isn't new from the publisher."""
    from health_data_registry.adapters import method_digest

    before = latest_snapshot(lake, ds.id)
    if before is None or present is None:
        return []
    old = before[1]
    notes = []
    if note := row_drop_note(ds, report.row_count, old.row_count):
        notes.append(note)
    same_way = old.method.get("digest") == method_digest(ds.entry)
    fields = old.silver.get("fields") if same_way else None
    if fields and (new := sorted(present - set(fields))):
        notes.append(f"The publisher now also sends: {', '.join(new)}. The registry doesn't read them yet.")
    return notes


def row_drop_note(ds: Dataset, rows: int, before: int, *, earlier: bool = False) -> str | None:
    """What an answer says when a copy has far fewer rows (the configured fraction, ingestion.yaml) than the copy
    before it (``earlier``: a copy further back), else None. Shared with export-public, which compares with the last
    published release (publish.py)."""
    from health_data_registry.landing import ingestion

    config = None if ds.root is None else ingestion(ds.root)
    if config is None or rows >= before * (1 - config.row_drop_warn_fraction):
        return None
    other = "an earlier one" if earlier else "the one before it"
    return f"This copy has {rows:,} rows; {other} had {before:,}. Rows may be missing."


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


def _checked(db: Path, ds: Dataset) -> QualityReport:
    """A stored copy's checks: the contract's rules, that no two rows share its key, and that the catalog lists
    every condition name it holds."""
    from health_data_registry.transform_gen import (
        primary_key,
    )  # imported here: only a check of a copy needs it

    keyed = key_rules(primary_key(ds.contract), rules_for(ds.contract))
    return check_snapshot(str(db), ds.contract, ds.id, (*keyed, *_label_rules(db, ds)))


def _label_rules(db: Path, ds: Dataset) -> tuple[Rule, ...]:
    """unlisted_label_rules for the condition names this copy holds. A column that can't be read adds nothing here:
    the contract's checks of the same file report that, and `validate` fails on a copy it can't read."""
    dim = ds.entry.conditions.dimension
    if dim is None:
        return ()
    column = ds.semantic.dimension(dim).column
    quoted = quote_ident(column)
    con = duckdb.connect(str(db), read_only=True)
    try:
        sql = f"SELECT DISTINCT {quoted} FROM {quote_ident(ds.id)} WHERE {quoted} IS NOT NULL"  # noqa: S608
        values = [r[0] for r in con.execute(sql).fetchall()]
    except duckdb.Error:
        return ()
    finally:
        con.close()
    return unlisted_label_rules(column, ds.unlisted_labels(values))


def judge_snapshot(snapshot: Path, ds: Dataset) -> dict[str, Any]:
    """The contract's current quality rules, run again read-only on a kept snapshot's data.duckdb, as a manifest's
    `quality` record. Promotion and export-public decide from this, never from the record stored at build time,
    which a snapshot from before the rules lacks and which a later rule edit leaves stale. A file that is missing
    or can't be opened is a check that could not run, so it blocks (fail closed)."""
    db = snapshot / "data.duckdb"
    try:
        if not db.is_file():
            raise FileNotFoundError(f"{db.name} is missing from the snapshot")
        return _checked(db, ds).as_dict()
    except (OSError, duckdb.Error) as e:
        error = {"test": WHOLE_RUN, "error": (str(e).splitlines() or [type(e).__name__])[0]}
        return QualityReport((), (error,), expected_ids(ds.contract)).as_dict()


def _promote(lake: Path, ds: Dataset, manifest: Manifest) -> None:
    """Point LATEST at a new snapshot, unless a check never ran (QualityReport.blocking): then the snapshot and its raw records stay on disk for inspection, LATEST keeps naming the
    copy before it, and QualityBlocked says why. A partial development sample is never published, so its rules
    are reported as caveats only. A check of the contract's that has no result never ran, so it blocks too.

    A load flagged person-level is kept the same way and is never made LATEST, partial or not."""
    if manifest.person_level:
        raise PersonLevelFlagged(person_level_message(ds.id, manifest.person_level))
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
