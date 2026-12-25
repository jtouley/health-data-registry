"""The hosted read path: published hub releases and the run-time cache for restricted sources.

Where the server reads each source from (query.Engine decides, in this order):

1. The local lake (store.lake_root: $HDR_LAKE as a full path, else a per-user data folder, never the working
   folder), when it holds a snapshot: maintainers and CI, after `refresh`. Each time the server connects, a lake
   snapshot is checked (verify_lake_snapshot): dataset id, snapshot id, contract version, review status, owner,
   and the sha256 of data.duckdb against its own manifest. One that fails is refused in plain words, never read.
   The manifest sits beside the data, so this catches damage, not tampering.
2. A redistributable source: the published release on the open data hub ($HDR_HUB, hf://datasets/<org>/<name>,
   read at an immutable release: pinned with @release-<run date>, or else the newest release tag; a branch such
   as main is refused; a local directory stands in for the Hub in tests). The hosted server takes the newest tag
   its contracts can read (Hub._readable_release). A release tag is resolved once to the
   commit it names, every file is downloaded at that commit, and provenance records both, because a tag on the Hub
   can be moved; a URL pinned to a full commit id is read at that commit. Only the Parquet file a question needs
   is downloaded, into a bounded local cache ($HDR_CACHE_MAX_GB, default 5, least recently used evicted), and it
   is checked against the release manifest's sha256 before use, and again each time the server reconnects. A
   release built with another contract version than the installed contract is refused (fail closed), unless a
   maintainer's compatibility decision (decisions.py, read through the registry) lets the installed contract text
   read the exact contract text (sha256) the release was built with, or every change since that text is metadata
   (ADR 0026). The text is the one contracts/_history keeps, else the release's own copy (contract.odcs.yaml beside
   the data), read only when its sha256 is the one the release manifest records.
   No token is needed for a public dataset.
3. A restricted source (licence.redistribution false, e.g. WHO GHO): answered from its privately
   saved tables (kept_live.py), else fetched from the publisher by live.py and held in memory only for a few
   minutes; the publisher's raw data is never written to disk.

The cache lives at $HDR_CACHE (default ~/.cache/health-data-registry). Clients keep only normalised tables
there; the publishers' raw bytes stay in the maintainers' lake.

What the sha256 check proves: that the downloaded file is the one the release manifest names. It does not prove
that the manifest, the hub account or the publisher is trustworthy. Release integrity and publisher provenance
are separate controls; signed manifests (e.g. Sigstore) and build attestations (SLSA provenance) for each
release would add them, and are not in place yet.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import math
import os
import re
import shutil
import threading
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from health_data_registry import deadline, golive
from health_data_registry.build_manifest import BUILD_ID, SHA256, BuildManifestError, read_manifest
from health_data_registry.contract_changes import ChangeConfigError, load_config
from health_data_registry.contract_history import readable_from
from health_data_registry.data_findings import LOAD_RESULTS
from health_data_registry.publish import CONTRACT_FILE, HF_PREFIX, data_path, hf_repo_id
from health_data_registry.registry import Dataset
from health_data_registry.staging import StagingReport
from health_data_registry.store import Manifest, sha256_file

# The project's public hub. Until its first release-<run date> tag exists, reading from it is refused plainly.
DEFAULT_HUB: str | None = "hf://datasets/jtouley/health-data-registry"
# HDR_HUB=off reads no hub at all (tests, and maintainers working only from their own lake).
HUB_OFF = frozenset({"off", "none", "0"})


class HubError(ValueError):
    """The hub release can't be used for this source; the message says why in plain words.

    `phrase` is the same reason as the few words suggest_datasets puts after a source's id ("isn't served by this
    server (...)"); every refusal Hub.why_unreadable gives has one, so describing a source and reading its
    numbers always agree."""

    def __init__(
        self, code: str, message: str, *, phrase: str | None = None, release_version: str | None = None
    ) -> None:
        super().__init__(message)
        self.code = code
        self.phrase = phrase
        self.release_version = release_version  # contract_mismatch: the version the release was built with


def cache_root() -> Path:
    env = os.environ.get("HDR_CACHE")
    return Path(env).expanduser().resolve() if env else Path.home() / ".cache" / "health-data-registry"


def hub_from_env() -> str | None:
    env = os.environ.get("HDR_HUB", "").strip()
    if env.casefold() in HUB_OFF:
        return None
    return env or DEFAULT_HUB


RELEASE_TAG = re.compile(r"^release-\d{4}-\d{2}-\d{2}(\.\d+)?$")
_COMMIT = re.compile(r"^[0-9a-f]{40}$")

DEFAULT_CACHE_MAX_BYTES = 5 * 1024**3
MIN_CACHE_GB = 0.5
logger = logging.getLogger(__name__)


def cache_max_bytes() -> int:
    """The cache limit from HDR_CACHE_MAX_GB: a finite number of gigabytes, at least MIN_CACHE_GB.

    Anything else (empty, '5GB', 0, a negative number, nan, inf) falls back to the default with a warning in the
    log, so a mistyped setting never stops the server or empties the cache on every question.
    """
    env = os.environ.get("HDR_CACHE_MAX_GB", "").strip()
    if not env:
        return DEFAULT_CACHE_MAX_BYTES
    try:
        gb = float(env)
    except ValueError:
        gb = math.nan
    if not math.isfinite(gb) or gb < MIN_CACHE_GB:
        logger.warning(
            "HDR_CACHE_MAX_GB=%r is not a number of gigabytes of at least %s; using the default of 5",
            env,
            MIN_CACHE_GB,
        )
        return DEFAULT_CACHE_MAX_BYTES
    return int(gb * 1024**3)


# Files a reader holds open (a DuckDB view reads them by path), shared by every Hub on the same cache root: a
# pinned-release Hub and the main one evict from the same tree, so neither may remove what the other's views read.
# cache root -> path -> number of Hubs using it.
_IN_USE: dict[Path, Counter[Path]] = {}
_IN_USE_LOCK = threading.Lock()
ETAG_TIMEOUT_S = (
    10.0  # the release lookup before a download; capped by the call's deadline on the hosted server
)


def _in_use_at(root: Path) -> Counter[Path]:
    with _IN_USE_LOCK:
        return _IN_USE.setdefault(root.resolve(), Counter())


def is_immutable_ref(rev: str) -> bool:
    """A release tag (release-<run date>[.<n>]) or a full commit id; never a branch such as main."""
    return bool(RELEASE_TAG.fullmatch(rev) or _COMMIT.fullmatch(rev))


def full_commit(rev: str | None) -> str | None:
    """`rev` when it is a full commit id, else None (a tag, or nothing): what provenance records as the commit."""
    return rev if rev is not None and _COMMIT.fullmatch(rev) else None


def _release_order(tag: str) -> tuple[str, int]:
    date, _, n = tag.removeprefix("release-").partition(".")
    return date, int(n or 1)


def newest_release(tags: list[str]) -> str | None:
    """The newest release tag: latest run date, then the latest correction of that date."""
    found = [t for t in tags if RELEASE_TAG.fullmatch(t)]
    return max(found, key=_release_order) if found else None


def hub_notes(snapshot: dict[str, Any]) -> list[str]:
    """The snapshot's plain-words notes, so a hosted answer carries the same caveats as a lake answer.

    The staging notes (a flag code the contract doesn't list) are rebuilt from the snapshot's silver section too,
    for a release whose snapshot notes leave them out.
    """
    notes = [str(n) for n in snapshot.get("notes") or []]
    silver = snapshot.get("silver") or {}
    unlisted = {str(k): tuple(str(c) for c in v) for k, v in (silver.get("unlisted_codes") or {}).items()}
    report = StagingReport(
        row_count=int(silver.get("row_count") or 0),
        unlisted_codes=unlisted,
        problems=tuple((str(c), str(r), int(n)) for c, r, n in silver.get("problems") or []),
        absent=tuple(str(f) for f in silver.get("absent") or []),
    )
    return notes + [n for n in report.notes() if n not in notes]


def contract_compatible(ds: Dataset, release_version: str, release_sha256: str | None) -> bool:
    """The installed contract can read data built with `release_version`: the same version; the exact earlier text
    (version and sha256) a maintainer's decision in force allows (decisions.py, through the registry:
    Dataset.compatible_from); or an exact earlier text from which every change is metadata, which needs no decision
    (the maintainer's decision of 20 Dec 2026; contract_history.py, Dataset.metadata_from, computed at load). There is
    no list in code; a release that doesn't record its contract's sha256 fails closed, as does any other version."""
    if release_version == ds.contract.version:
        return True
    if release_sha256 is None:
        return False
    if (release_version, release_sha256) in ds.compatible_from:
        return True
    if (release_version, release_sha256) in ds.metadata_from:
        _log_metadata_read(ds, release_version, release_sha256)
        return True
    return False


_METADATA_READS_LOGGED: set[tuple[str, str, str]] = set()


def _log_metadata_read(ds: Dataset, release_version: str, release_sha256: str) -> None:
    """Say once per process, in the server log, that a release or snapshot built with an earlier text was read
    because every change since is metadata: the dataset id and both versions only, never a request's content."""
    key = (ds.id, release_version, ds.contract.version)
    if key not in _METADATA_READS_LOGGED:
        _METADATA_READS_LOGGED.add(key)
        logger.info(
            "%s: reading data built with contract %s (sha256 %s...) under %s without a decision: every change "
            "since is metadata",
            ds.id, release_version, release_sha256[:12], ds.contract.version,
        )  # fmt: skip


# Whether an earlier contract text, by (dataset, its version, its sha256, the installed text's sha256), is read by
# the installed one. The text is its sha256, so one download answers for every release that holds the same one.
_RELEASE_TEXTS: dict[tuple[str, str, str, str], bool] = {}


def _release_text_allows(hub: Hub, ds: Dataset, version: str, sha: object, files: Mapping[str, Any]) -> bool:
    """Every change from the release's own copy of its contract text to the installed contract is metadata
    (ADR 0026), by the code that reads contracts/_history (contract_history.readable_from). Asked only where
    nothing else allows the read, and the copy is fetched only for an earlier version; it is read only when its
    sha256 is the one the release's manifest records for the source's contract. A release without the copy, a
    copy that can't be read and any other doubt are False, which is the refusal given without it. A hub that can't
    be reached is raised as that (hub_unreachable): the next question asks again."""
    path = f"{ds.id}/{CONTRACT_FILE}"
    meta = files.get(path)
    if not isinstance(sha, str) or ds.root is None or not _release_is_older(ds, version):
        return False
    if not isinstance(meta, dict) or meta.get("sha256") != sha:
        return False
    key = (ds.id, version, sha, ds.contract_sha256)
    if key not in _RELEASE_TEXTS:
        try:
            local = hub.fetch(path)
            data = local.read_bytes()
            config = load_config(ds.root)
        except (HubError, ChangeConfigError, OSError) as e:
            if isinstance(e, deadline.DeadlineExceeded) or getattr(e, "code", "") == "hub_unreachable":
                raise  # no time or no connection is not an answer about the text
            logger.warning("%s: the release's contract text was not read (%s)", ds.id, type(e).__name__)
            return False
        if hashlib.sha256(data).hexdigest() != sha:
            local.unlink(missing_ok=True)  # never kept: the next question downloads it afresh
            return False
        found = readable_from(
            ds.contract.id, ds.contract.version, ds.contract.raw, config, [(f"{version}-{sha}.yaml", data)]
        )
        _RELEASE_TEXTS[key] = (version, sha) in found
    if _RELEASE_TEXTS[key]:
        _log_metadata_read(ds, version, sha)
    return _RELEASE_TEXTS[key]


def _semver_key(version: str) -> tuple[int, ...] | None:
    try:
        return tuple(int(x) for x in version.split("."))
    except ValueError:
        return None


def _release_is_older(ds: Dataset, release_version: str) -> bool:
    built, installed = _semver_key(release_version), _semver_key(ds.contract.version)
    return built is not None and installed is not None and built < installed


def mismatch_phrase(ds: Dataset, release_version: str) -> str:
    """mismatch_message's reason in a few words, by which side is newer (suggest_datasets)."""
    if _release_is_older(ds, release_version):
        return (
            "can't be read on this server right now (its open data release was built for an earlier way of "
            "reading this source, and hasn't been rebuilt yet)"
        )
    return (
        "can't be read until the tool is updated (its open data release was built for a newer way of reading this "
        "source than the tool knows)"
    )


NOT_ON_HUB_PHRASE = "isn't served by this server (it isn't in the open data release this server reads)"


def release_checks_note(ds: Dataset, source_manifest: Mapping[str, Any]) -> list[str]:
    """golive.CHECKS_PENDING for a source that passed the go-live checks when its release was built from another
    contract text than the one that passed (same version, by a decision in force, or recorded before the text
    changed): the checks passed for how its figures are read now, not for this copy (ADR 0024). A source that
    hasn't passed carries the note already (registry.standing_notes), so it is never said twice."""
    text = (source_manifest.get("contract") or {}).get("sha256")
    if ds.golive.ready and text is not None and text != ds.contract_sha256:
        return [golive.CHECKS_PENDING]
    return []


def mismatch_message(ds: Dataset, release_version: str) -> str:
    """The clinician's refusal for a release built with another contract version, by which side is newer."""
    if _release_is_older(ds, release_version):
        return (
            f"The open data release for {ds.entry.title} was built for an earlier version of how this dataset is "
            "described, and hasn't been rebuilt yet. No numbers were read. Ask again after the next release, or "
            "use list_sources to see what else is available."
        )
    return (
        f"The open data release for {ds.entry.title} was built for a newer version of how this dataset is "
        "described than this tool knows. No numbers were read. Update the tool (the Something's wrong helper shows "
        "how), then ask again."
    )


def not_on_hub_message(ds: Dataset) -> str:
    """The clinician's refusal for a source the release this server reads doesn't hold (its next step is
    query.NEXT_STEPS["not_on_hub"]). No release tag: a physician is never given one (hard rule 17)."""
    return (
        f"{ds.entry.title} isn't in the open data release this server reads, so no numbers were read for it."
    )


LAKE_UNVERIFIED = "lake_unverified"
# The files of a lake snapshot the server reads: only data.duckdb is attached. export-public also checks
# data.parquet, the file it publishes (store.SNAPSHOT_FILES).
READ_FILES = ("data.duckdb",)

# sha256 of files already hashed in this process, by (path, device, inode, size, mtime, ctime). A file whose
# stat stamp is unchanged is not hashed again on every reconnect; the first check in each process always hashes,
# because this cache lives in memory only. A change that keeps every part of the stamp (including the inode
# change time, which a program can't set) would go unseen until the server restarts.
_HASHED: dict[tuple[str, int, int, int, int, int], str] = {}


DROPPED_PHRASE = "isn't served by this server (the newest open data release no longer holds it)"


def dropped_message(ds: Dataset) -> str:
    """The clinician's refusal for a source the newest release no longer holds, when an earlier one is read."""
    return f"{ds.entry.title} is no longer in the newest open data release, so no numbers were read for it."


def fingerprint(path: Path) -> str:
    """sha256_file(path), hashed once per process while the file's stat stamp stays the same."""
    st = os.stat(path)
    key = (str(path.resolve()), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    found = _HASHED.get(key)
    if found is None:
        found = _HASHED[key] = sha256_file(path)
    return found


def _owned_privately(path: Path) -> bool:
    """On Unix: owned by this user and not writable by group or others. Always true where there are no owners."""
    getuid = getattr(os, "getuid", None)
    if getuid is None:  # Windows
        return True
    st = os.lstat(path)
    return st.st_uid == getuid() and not st.st_mode & 0o022


def verify_lake_snapshot(
    ds: Dataset, path: Path, manifest: Manifest, files: tuple[str, ...] = READ_FILES
) -> None:
    """Check a local lake snapshot, as a hub file is checked, when the server connects (issue #74).

    The manifest must name this dataset and this snapshot, be built with a contract version the installed one
    can read, claim no review the catalogue doesn't record, and list a sha256 for each of ``files``; each file must
    be a regular file (not a link) that matches it. On Unix the snapshot folder and its files must belong to this
    user and not be writable by anyone else. Raises HubError (code LAKE_UNVERIFIED) with the reason in plain words.

    When: Engine.connect calls this each time it (re)connects, checking data.duckdb, the one file it attaches;
    export-public calls it with SNAPSHOT_FILES before publishing. DuckDB then reads the file by its path, so a
    change made after the check is read until the next reconnect.

    What it proves: that the files are the ones the manifest names, so a damaged or half-written snapshot is
    caught. The manifest sits in the same folder as the data, so anyone who can write the snapshot can also write
    matching fingerprints: these checks catch damage, not tampering. The defence against a planted lake is where
    the lake is read from (store.lake_root: never the working folder) and the ownership check above.
    """

    def refuse(why: str) -> HubError:
        return HubError(
            LAKE_UNVERIFIED,
            f"The local copy of {ds.entry.title} was not used, because {why}. No numbers were read from it.",
        )

    if manifest.dataset != ds.id or manifest.snapshot_id != path.name:
        raise refuse("its manifest describes a different dataset or snapshot")
    if not contract_compatible(ds, manifest.contract_version, manifest.contract_sha256):
        raise refuse(
            f"it was built with version {manifest.contract_version} of the {ds.id} contract, but this server "
            f"reads version {ds.contract.version}, so the columns may not mean the same thing"
        )
    # A snapshot built with another (decided compatible) version may have been reviewed then; answers take their
    # review state from the registry's decisions, never from the manifest, so only the same version is compared.
    if (
        manifest.contract_version == ds.contract.version
        and manifest.catalog_status == "reviewed"
        and ds.entry.status != "reviewed"
    ):
        raise refuse("it claims a maintainer review that the catalogue does not record")
    listed = manifest.files
    if not isinstance(listed, dict) or not all(isinstance(v, str) for v in listed.values()):
        raise refuse("its manifest's list of fingerprints (sha256) is damaged")
    try:
        if not _owned_privately(path):
            raise refuse("its folder belongs to another user or can be changed by other users")
        for name in files:
            expected = listed.get(name)
            if not expected:
                raise refuse(f"its manifest has no fingerprint (sha256) for {name}; it predates these checks")
            file = path / name
            if file.is_symlink() or not file.is_file() or fingerprint(file) != expected:
                raise refuse(f"its {name} does not match the fingerprint (sha256) in its manifest")
            if not _owned_privately(file):
                raise refuse(f"its {name} belongs to another user or can be changed by other users")
    except OSError as e:  # unreadable, or removed while being checked; the message never names the path
        raise refuse("its files could not be read") from e


def _split(url: str) -> tuple[str, str | None]:
    """hf://datasets/<org>/<name>[@rev] -> (<org>/<name>, rev)."""
    repo = hf_repo_id(url)
    rest = url.removeprefix(HF_PREFIX).strip("/")
    rev = rest.split("@", 1)[1].split("/")[0] if "@" in rest else None
    return repo, rev


def evict(root: Path, max_bytes: int, keep: set[Path]) -> list[Path]:
    """Keep a cache under max_bytes: remove the least recently used files first, never one in `keep`."""
    files = [p for p in root.rglob("*") if p.is_file()] if root.is_dir() else []
    total = sum(p.stat().st_size for p in files)
    removed: list[Path] = []
    # Last use is the modification time fetch() sets on every read (os.utime): access times are not kept on
    # relatime or noatime mounts, so they can't order a cache.
    for p in sorted(files, key=lambda f: f.stat().st_mtime_ns):
        if total <= max_bytes:
            break
        if p.resolve() in keep:
            continue
        total -= p.stat().st_size
        p.unlink()
        removed.append(p)
    return removed


def release_build(rel: dict[str, Any], sm: dict[str, Any]) -> tuple[str | None, str | None]:
    """The build a source's release entry names ({build_id, manifest, sha256}), as the release states it: (None,
    None) for a release made before build manifests. A build that is not a build id and a sha256, or that differs
    from the release's own `build` or from the sha256 its file list gives build.json, is refused (HubError), so
    provenance never repeats a claim the release contradicts. Hub.snapshot then checks build.json itself
    (Hub.checked_build)."""
    build = sm.get("build")
    if build is None:
        return None, None
    build_id = build.get("build_id") if isinstance(build, dict) else None
    sha = build.get("sha256") if isinstance(build, dict) else None
    listed = ((rel.get("files") or {}).get("build.json") or {}).get("sha256")
    if not (
        isinstance(build_id, str)
        and BUILD_ID.fullmatch(build_id)
        and isinstance(sha, str)
        and SHA256.fullmatch(sha)
        and rel.get("build") == build
        and listed == sha
    ):
        raise HubError(
            "hub_bad_manifest",
            "The hub release's manifest.json names its build inconsistently, so its sources were not used. Ask "
            "the maintainer to publish the release again.",
        )
    return build_id, sha


BAD_BUILD = (
    "The hub release's build record (build.json) is damaged or is not the one its manifest names, so its sources "
    "were not used. Ask the maintainer to publish the release again."
)
BUILD_FILE = "build.json"
OPS_LOGGER = "health_data_registry.ops"


def _no_earlier_fits(ds: Dataset, why: HubError) -> bool:
    """Whether a release refusing `ds` this way means every release before it refuses it too: it was built for an
    earlier contract, and older releases only have older ones. A source it merely lacks may be in an older one."""
    return why.release_version is not None and _release_is_older(ds, why.release_version)


@dataclass
class Hub:
    """One open data hub, read at an immutable release.

    An unpinned hub URL is resolved to its newest release-<run date> tag (with `serves`, the newest one that
    can be read for them), never to a moving branch; a pin to
    anything but a release tag or a full commit id is refused, because answers from it could not be reproduced.
    A Hub tag can be moved, so a release tag is resolved once to the commit it names (list_repo_refs) and every
    file is downloaded at that commit, into a cache folder named by the commit. The tag and the commit are recorded
    in every result's provenance (release_ref, release_commit). A local release directory has no commit.
    """

    url: str
    cache: Path
    max_bytes: int = field(default_factory=cache_max_bytes)
    api: Any = field(default=None, repr=False)  # a huggingface_hub.HfApi; None builds one without a token
    # The sources this server reads from the hub. With any, an unpinned hub URL resolves to the newest release that
    # reads them all (_readable_release). With none (stdio, the CLI, pinned pages), simply to the newest.
    serves: tuple[Dataset, ...] = field(default=(), repr=False)
    _resolving: threading.Lock = field(default_factory=threading.Lock, repr=False)
    # Sources the newest release no longer holds, when an earlier one was chosen: still not read.
    _dropped: frozenset[str] = field(default=frozenset(), repr=False)
    _release: dict[str, Any] | None = field(default=None, repr=False)
    _rev: str | None = field(default=None, repr=False)
    _commit: str | None = field(default=None, repr=False)  # the commit _rev names (remote hubs only)
    _build: dict[str, Any] | None = field(default=None, repr=False)  # build.json, checked (checked_build)
    # Files this hub handed to a reader (a DuckDB view reads them by path). They are counted in the registry
    # shared by every Hub on this cache (_IN_USE) and never evicted until release_files() gives them back.
    _in_use: set[Path] = field(default_factory=set, repr=False)
    # The sha256 each file handed out was checked against, so a reconnect can check it again (still_intact).
    _verified: dict[Path, str] = field(default_factory=dict, repr=False)

    def still_intact(self, local: Path) -> bool:
        """A cached file handed out by snapshot() is still there and still has the sha256 it was checked against.

        The cache is an ordinary folder another program can change after the first check, so the server checks
        again whenever it reconnects (hashing again only when the file's stat stamp changed: see fingerprint). A
        file that fails is removed, and downloaded and checked afresh on next use. Between reconnects DuckDB reads
        the file by its path, so a change made after a check is read until the next reconnect.
        """
        key = local.resolve()
        expected = self._verified.get(key)
        try:
            if expected is not None and local.is_file() and fingerprint(local) == expected:
                return True
        except OSError:
            pass  # unreadable: treated as changed
        self._verified.pop(key, None)
        self._let_go(key)
        try:
            local.unlink(missing_ok=True)
        except OSError:
            logger.warning("a changed file in the hub cache could not be removed")
        return False

    def in_use(self) -> set[Path]:
        """Every file any Hub on this cache has handed to a reader and not given back."""
        shared = _in_use_at(self.cache / "hub")
        with _IN_USE_LOCK:
            return {p for p, n in shared.items() if n > 0}

    def _hold(self, path: Path) -> None:
        if path in self._in_use:
            return
        self._in_use.add(path)
        shared = _in_use_at(self.cache / "hub")
        with _IN_USE_LOCK:
            shared[path] += 1

    def _let_go(self, path: Path) -> None:
        """Give back one file this hub held (it failed its re-check and is removed)."""
        if path not in self._in_use:
            return
        self._in_use.discard(path)
        shared = _in_use_at(self.cache / "hub")
        with _IN_USE_LOCK:
            shared[path] -= 1
            if shared[path] <= 0:
                del shared[path]

    def release_files(self) -> None:
        """Give back this hub's files (its engine is closed), so the cache may evict them again."""
        shared = _in_use_at(self.cache / "hub")
        with _IN_USE_LOCK:
            for p in self._in_use:
                shared[p] -= 1
                if shared[p] <= 0:
                    del shared[p]
        self._in_use.clear()

    @property
    def is_remote(self) -> bool:
        return self.url.startswith(HF_PREFIX)

    def revision(self) -> str:
        """The immutable reference this hub is read at (resolved once): a release tag, or a pinned full commit id."""
        return self._rev if self._rev is not None else self._resolve()

    def commit(self) -> str | None:
        """The commit the release is read at (resolved once with revision()); None for a local release directory."""
        if self._rev is None:
            self._resolve()
        return self._commit

    def _tag_cache_path(self, repo: str) -> Path:
        return self.cache / "hub" / repo.replace("/", "--") / ".tag-commits.json"

    def _read_cached_tags(self, repo: str) -> dict[str, str]:
        path = self._tag_cache_path(repo)
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(raw, dict):
            return {}
        return {
            str(k): str(v)
            for k, v in raw.items()
            if isinstance(k, str) and isinstance(v, str) and _COMMIT.fullmatch(v)
        }

    def _save_cached_tag(self, repo: str, tag: str, commit: str) -> None:
        path = self._tag_cache_path(repo)
        tags = self._read_cached_tags(repo)
        tags[tag] = commit
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(tags, sort_keys=True), encoding="utf-8")
        except OSError:
            pass

    def _dropped_path(self, repo: str, tag: str) -> Path:
        return self._tag_cache_path(repo).with_name(f".dropped-{tag}.json")

    def _save_dropped(self, repo: str, tag: str) -> None:
        """Keep, beside the cached tag, the sources not to read from it, so an offline restart still refuses them."""
        path = self._dropped_path(repo, tag)
        try:
            if self._dropped:
                path.write_text(json.dumps(sorted(self._dropped)), encoding="utf-8")
            else:
                path.unlink(missing_ok=True)
        except OSError:
            pass

    def _read_dropped(self, repo: str, tag: str) -> frozenset[str]:
        try:
            raw = json.loads(self._dropped_path(repo, tag).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return frozenset()
        return frozenset(str(x) for x in raw) if isinstance(raw, list) else frozenset()

    def _cached_tag_fallback(self, repo: str, rev: str | None) -> tuple[str, str] | None:
        cached = self._read_cached_tags(repo)
        base = self.cache / "hub" / repo.replace("/", "--")
        if rev is not None:
            commit = cached.get(rev)
            return (rev, commit) if commit and (base / commit).is_dir() else None
        available = [t for t, c in cached.items() if (base / c).is_dir()]
        newest = newest_release(available)
        return (newest, cached[newest]) if newest is not None else None

    def _offline_tag(self, repo: str, rev: str | None, why: HubError) -> tuple[str, str]:
        """The cached release to read when the hub's tags can't be listed, with what it must not serve; else `why`."""
        if why.code != "hub_unreachable" or (found := self._cached_tag_fallback(repo, rev)) is None:
            raise why
        if rev is None:
            self._dropped = self._read_dropped(repo, found[0])
        return found

    def _resolve_remote_tag(self, repo: str, rev: str | None) -> tuple[str, str]:
        try:
            tags = self._release_tags(repo, f"find release {rev}" if rev else "find its newest release")
        except HubError as e:
            return self._offline_tag(repo, rev, e)
        newest = rev if rev is not None else newest_release(list(tags))
        if rev is None and newest is not None and self.serves:
            newest = self._readable_release(repo, tags, newest)
        if newest is None:
            raise HubError(
                "no_release",
                f"The open data hub ({self.url}) has no published release yet, so there is no data to read from "
                "it. Nothing was guessed. Try again after the first release, or use get_provenance and "
                "list_sources to see what this server covers.",
            )
        commit = tags.get(newest)
        if not (isinstance(commit, str) and _COMMIT.fullmatch(commit)):
            raise HubError(
                "release_not_found",
                f"The open data hub ({self.url}) has no release {newest}, so nothing was read from it. Run the "
                "Something's wrong helper: it shows how to point the tool at a dated release, or at the newest "
                "one.",
            )
        self._save_cached_tag(repo, newest, commit)
        if rev is None and self.serves:
            self._save_dropped(repo, newest)
        return newest, commit

    def _unread(self, repo: str, tag: str, commit: str) -> dict[str, HubError]:
        """Why the release at `tag` refuses each source this server serves that it can't read (why_unreadable)."""
        if not _COMMIT.fullmatch(commit):
            raise HubError("release_not_found", f"The open data hub ({self.url}) has no release {tag}.")
        at = Hub(url=f"{HF_PREFIX}{repo}", cache=self.cache, max_bytes=self.max_bytes, api=self.api,
                 _rev=tag, _commit=commit)  # fmt: skip
        return {ds.id: why for ds in self.serves if (why := at.why_unreadable(ds)) is not None}

    def _earlier_fit(
        self, repo: str, tags: Mapping[str, Any], older: list[str], wanted: Mapping[str, Dataset],
        unread: Mapping[str, HubError],
    ) -> str | None:  # fmt: skip
        """The first of `older` (newest first) that reads every source in `wanted`, or None."""
        why = unread
        for tag in older:
            if any(_no_earlier_fits(wanted[k], e) for k, e in why.items() if k in wanted):
                return None
            try:
                why = self._unread(repo, tag, str(tags[tag]))
            except HubError as e:
                if e.code == "hub_unreachable":
                    raise
                logging.getLogger(OPS_LOGGER).warning(
                    "hub release %s skipped: it could not be checked (%s)", tag, e.code
                )
                continue
            if not wanted.keys() & why.keys():
                return tag
        return None

    def _readable_release(self, repo: str, tags: Mapping[str, Any], newest: str) -> str:
        """The newest release in which this server can read every source the newest one holds, else the newest (whose
        refusals are then per source). A release built from newer contracts than this server's would otherwise refuse
        every changed source until the server is updated. A source the newest no longer holds stays unread from an
        earlier one. Says which it chose and why, in source ids and tags only.

        The search stops at a release built for an earlier contract than this server reads.
        """
        older = sorted((t for t in tags if RELEASE_TAG.fullmatch(t)), key=_release_order, reverse=True)
        older = older[older.index(newest) + 1 :]
        ops = logging.getLogger(OPS_LOGGER)
        try:
            unread = self._unread(repo, newest, str(tags[newest]))
            mismatched = {k for k, e in unread.items() if e.code == "contract_mismatch"}
            wanted = {ds.id: ds for ds in self.serves if ds.id not in unread or ds.id in mismatched}
            if not mismatched:
                ops.info("hub release %s chosen: the newest, and it reads every source it holds", newest)
                return newest
            if (at := self._earlier_fit(repo, tags, older, wanted, unread)) is not None:
                self._dropped = frozenset(k for k, e in unread.items() if e.code == "not_on_hub")
                ops.warning(
                    "hub release %s chosen over the newest, %s: this version can't read these sources in the "
                    "newest: %s. Update the server to read the newest release",
                    at, newest, ", ".join(sorted(mismatched)),
                )  # fmt: skip
                return at
        except HubError as e:
            if e.code == "hub_unreachable":
                raise  # nothing is settled, so the next question chooses again
            ops.warning(
                "hub release %s chosen: the newest. Checking whether this version can read it failed (%s); "
                "restart to check again",
                newest, e.code,
            )  # fmt: skip
            return newest
        behind = sorted(k for k in mismatched if _no_earlier_fits(wanted[k], unread[k]))
        ahead = sorted(mismatched - set(behind))
        ops.warning(
            "hub release %s chosen: the newest, as no earlier release fits. Refused until a release built with this "
            "version's contracts is published: %s. Refused until the server is updated: %s",
            newest, ", ".join(behind) or "none", ", ".join(ahead) or "none",
        )  # fmt: skip
        return newest

    def _resolve(self) -> str:
        """Set the reference and its commit together, once both are known (a failed lookup leaves neither). One
        caller at a time: the warm-up and a first question must never settle on different releases."""
        left = deadline.remaining()
        if not self._resolving.acquire(timeout=-1 if left is None else max(0.0, left)):
            raise deadline.DeadlineExceeded()
        try:
            return self._rev if self._rev is not None else self._resolve_locked()
        finally:
            self._resolving.release()

    def _resolve_locked(self) -> str:
        if not self.is_remote:
            tag = str(self.release().get("tag") or "")
            if not RELEASE_TAG.fullmatch(tag):
                raise HubError("not_a_release", f"The hub copy at {self.url} is not a tagged release.")
            self._rev = tag
            return tag
        repo, rev = _split(self.url)
        if rev is not None:
            if not is_immutable_ref(rev):
                raise HubError(
                    "not_reproducible",
                    f"The hub is set to '{rev}', which moves as new data arrive, so answers could not be "
                    "reproduced. Run the Something's wrong helper: it shows how to point the tool at a dated "
                    "release, or at the newest one.",
                )
            if _COMMIT.fullmatch(rev):  # a full commit id: read at that commit, with no tag
                self._commit = self._rev = rev
                return rev
        tag, commit = self._resolve_remote_tag(repo, rev)
        self._commit, self._rev = commit, tag
        return tag

    def _release_tags(self, repo: str, why: str) -> dict[str, Any]:
        """The hub's tags, each with the commit it names now (bounded by the hosted call's deadline)."""
        try:
            api = self.api
            if api is None:
                from huggingface_hub import HfApi

                api = HfApi(token=False)  # public datasets: no sign-in, ever
            # Bounded by the hosted call's deadline: a slow lookup never holds the engine past it.
            refs = deadline.bounded(lambda: api.list_repo_refs(repo, repo_type="dataset"))
            return {str(t.name): getattr(t, "target_commit", None) for t in refs.tags}
        except deadline.DeadlineExceeded:
            raise
        except Exception as e:  # noqa: BLE001 - every lookup failure becomes one plain refusal
            raise HubError(
                "hub_unreachable",
                f"The open data hub ({self.url}) could not be reached to {why}. Check the internet connection "
                "and try again.",
            ) from e

    def _cache_dir(self) -> Path:
        if self.is_remote:
            repo, _ = _split(self.url)
            # Keyed by the commit, not the tag: a moved tag never reuses files cached under its old commit.
            return self.cache / "hub" / repo.replace("/", "--") / str(self.commit())
        return self.cache / "hub" / "local" / Path(self.url).resolve().name

    def fetch(self, path_in_repo: str) -> Path:
        """One file of the release, in the local cache (downloaded on first use; the cache stays bounded)."""
        if self.is_remote:
            from huggingface_hub import hf_hub_download

            repo, _ = _split(self.url)
            # Every file at the one commit the release tag named when it was resolved.
            rev = str(self.commit())
            local_dir = str(self._cache_dir())
            # On the hosted server the whole download, not only its start, ends by the call's deadline: past it the
            # call answers in plain words and the download finishes (or fails) on its own, holding no engine lock.
            etag = deadline.cap(ETAG_TIMEOUT_S)
            try:
                got = Path(
                    deadline.bounded(
                        lambda: hf_hub_download(
                            repo,
                            path_in_repo,
                            repo_type="dataset",
                            revision=rev,
                            local_dir=local_dir,
                            etag_timeout=etag,
                            token=False,  # public datasets: no sign-in, ever
                        )
                    )
                )
            except deadline.DeadlineExceeded:
                raise
            except Exception as e:  # noqa: BLE001 - every download failure becomes one plain refusal
                from huggingface_hub.errors import RemoteEntryNotFoundError, RevisionNotFoundError

                cached = Path(local_dir) / path_in_repo
                if cached.is_file():
                    got = cached
                elif isinstance(e, RemoteEntryNotFoundError | RevisionNotFoundError):
                    raise HubError(
                        "hub_missing_file", f"The hub release at {self.url} has no file {path_in_repo}."
                    ) from e
                else:
                    raise HubError(
                        "hub_unreachable",
                        f"The open data hub ({self.url}) could not be reached to download {path_in_repo}. Check the "
                        "internet connection and try again; nothing was changed on this computer.",
                    ) from e
        else:
            src = Path(self.url) / path_in_repo
            if not src.is_file():
                raise HubError(
                    "hub_missing_file", f"The hub release at {self.url} has no file {path_in_repo}."
                )
            local_root = self.cache / "hub" / "local" / Path(self.url).resolve().name
            got = local_root / path_in_repo
            got.parent.mkdir(parents=True, exist_ok=True)
            got.unlink(missing_ok=True)  # a verified copy is read-only (snapshot); a fresh copy replaces it
            shutil.copyfile(src, got)
        os.utime(got)  # most recently used
        evict(self.cache / "hub", self.max_bytes, keep={got.resolve(), *self.in_use()})
        return got

    def release(self) -> dict[str, Any]:
        if self._release is None:
            path = self.fetch("manifest.json")
            try:
                got = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(got, dict):
                    raise ValueError("manifest.json is not an object")
                self._release = got
            except ValueError as e:
                raise HubError(
                    "hub_bad_manifest", f"The hub release at {self.url} has a damaged manifest.json."
                ) from e
        return self._release

    def why_unreadable(self, ds: Dataset) -> HubError | None:
        """The refusal this release gives `ds` (with its `phrase`), or None when it can serve it, from the release
        manifest alone: no data file is downloaded. The same checks snapshot() makes before it reads anything, so a
        tool that only describes a source (suggest_datasets) and one that reads its numbers give the same reason.
        A release that can't be read at all, or whose manifest isn't shaped as a release's is, raises its own
        HubError (hub_unreachable, no_release, hub_bad_manifest)."""
        rel = self.release()
        sources = {} if rel.get("sources") is None else rel["sources"]
        files = {} if rel.get("files") is None else rel["files"]
        sm = sources.get(ds.id) if isinstance(sources, dict) else None
        if not isinstance(sources, dict) or not isinstance(files, dict) or not isinstance(sm, dict | None):
            raise HubError("hub_bad_manifest", f"The hub release at {self.url} has a damaged manifest.json.")
        if ds.id in self._dropped:
            return HubError("not_on_hub", dropped_message(ds), phrase=DROPPED_PHRASE)
        if not sm or not sm.get("hosted") or not sm.get("snapshot"):
            return HubError("not_on_hub", not_on_hub_message(ds), phrase=NOT_ON_HUB_PHRASE)
        contract = sm.get("contract") or {}
        if not isinstance(contract, dict) or not isinstance(sm.get("snapshot"), dict):
            raise HubError("hub_bad_manifest", f"The hub release at {self.url} has a damaged manifest.json.")
        # A dataset a maintainer kept until it passes the go-live checks (golive.py) is read only as the release it
        # was kept from holds it (same contract version, snapshot and data file), so its contract version is not
        # compared: it was built with the earlier text on purpose. Whether a source passed the checks never stops
        # it being read (ADR 0024); its answers say so (registry.standing_notes).
        if golive.grandfathered_match(ds, sm, files):
            return None
        release_cv = str(contract.get("version", ""))
        release_sha = contract.get("sha256")
        if not contract_compatible(
            ds, release_cv, str(release_sha) if release_sha else None
        ) and not _release_text_allows(self, ds, release_cv, release_sha, files):
            return HubError(
                "contract_mismatch",
                mismatch_message(ds, release_cv),
                phrase=mismatch_phrase(ds, release_cv),
                release_version=release_cv,
            )
        return None

    def held_checks_note(self, ds: Dataset) -> list[str]:
        """release_checks_note for a source this release serves, only when the release manifest has already been
        read (never fetches it): what list_caveats says beside the data answers' own note."""
        if self._release is None:
            return []
        try:
            if self.why_unreadable(ds) is not None:
                return []
        except HubError:  # a damaged manifest is told when a figure is asked
            return []
        return release_checks_note(ds, self._release["sources"][ds.id])

    def checked_build(self, rel: dict[str, Any], sm: dict[str, Any]) -> tuple[str | None, str | None]:
        """The build a source's release entry names (release_build), once build.json itself is checked: downloaded
        once per release, its sha256 is the one the release lists, its layout is a build manifest's, its build id
        is the hash of its pinned part (build_manifest.read_manifest), it is the build the release names, and it
        passed the release gate. Anything else is refused (HubError hub_bad_build). (None, None) for a release made
        before build manifests: nothing is downloaded."""
        build_id, sha = release_build(rel, sm)
        if build_id is None:
            return None, None
        if self._build is None:
            local = self.fetch(BUILD_FILE)
            try:
                if sha256_file(local) != sha:
                    raise BuildManifestError("build.json does not match its sha256 in manifest.json")
                doc = read_manifest(local)
                if doc["build_id"] != build_id or doc["verdict"].get("status") != "pass":
                    raise BuildManifestError("build.json is not the passed build the release names")
            except (BuildManifestError, OSError) as e:
                logging.getLogger(OPS_LOGGER).warning("hub release build.json refused: %s", type(e).__name__)
                with contextlib.suppress(OSError):
                    local.unlink()  # never kept: the next question downloads it afresh
                raise HubError("hub_bad_build", BAD_BUILD) from e
            self._build = doc
        if self._build["build_id"] != build_id:
            raise HubError("hub_bad_build", BAD_BUILD)
        return build_id, sha

    def snapshot(self, ds: Dataset) -> tuple[Path, Manifest]:
        """Download (or reuse) one source's Parquet file, verify it, and describe it as a Manifest.

        Fails closed (why_unreadable): a source the release doesn't host is never read; nor is a release built with
        another contract version than the installed one, unless a maintainer's compatibility decision in force lets the installed contract text read
        the release's exact contract text (contract_compatible). A file whose sha256 differs from the manifest is
        never read either.
        """
        ref = self.revision()
        rel = self.release()
        if (why := self.why_unreadable(ds)) is not None:
            if why.code == "contract_mismatch":
                logger.warning(
                    "hub release %s was built with %s contract %s; the server reads %s", ref, ds.id,
                    (rel["sources"][ds.id].get("contract") or {}).get("version", ""), ds.contract.version,
                )  # fmt: skip
            raise why
        sm = rel["sources"][ds.id]
        release_cv = str((sm.get("contract") or {}).get("version", ""))
        kept = golive.grandfathered_match(ds, sm, rel.get("files") or {})
        path = data_path(ds.id)
        meta = (rel.get("files") or {}).get(path)
        if not meta:
            raise HubError("hub_bad_manifest", f"The hub release's manifest does not list {path}.")
        local = self.fetch(path)
        if sha256_file(local) != meta["sha256"]:
            local.unlink(missing_ok=True)
            raise HubError(
                "hub_hash_mismatch",
                f"The downloaded copy of {ds.entry.title} does not match the release's fingerprint (sha256), so "
                "it was not used. It may have been damaged in transit; ask again to download it afresh, and "
                "report it if it keeps happening.",
            )
        # Verified: read-only from now on, so no query child can truncate it.
        with contextlib.suppress(OSError):
            local.chmod(0o444)
        self._hold(local.resolve())  # the server's views read this file from now on
        self._verified[local.resolve()] = str(meta["sha256"])
        allowed = set(Manifest.__dataclass_fields__)
        snap = {k: v for k, v in dict(sm["snapshot"]).items() if k in allowed}
        files = {f"{ds.id}/{k}": str(v["sha256"]) for k, v in (sm.get("files") or {}).items()}
        build_id, build_sha = self.checked_build(rel, sm)
        m = Manifest(
            **{
                **snap,
                "origin": "hub",
                "release_id": str(rel.get("release_id", "")),
                "release_ref": ref,
                "release_commit": self.commit(),
                "run_date": str(rel.get("run_date", "")),
                "release_contract_version": release_cv,
                "release_files": files,
                "notes": [
                    *hub_notes(snap),
                    *([golive.kept_note(ds)] if kept else []),
                    *release_checks_note(ds, sm),
                ],
                # The release's dbt results, and those of the load itself, which answers read (data_findings.py).
                "quality": {
                    **(sm.get("quality") or {}),
                    LOAD_RESULTS: list((snap.get("quality") or {}).get("results") or ()),
                },
                "build_id": build_id,
                "build_manifest_sha256": build_sha,
            }
        )
        return local, m
