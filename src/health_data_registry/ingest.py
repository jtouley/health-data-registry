"""The ingest job (ADR 0029): every source that isn't a whole-file refresh, run by one command from the catalog.

    health-data-registry ingest-jobs <kind> [--scheduled]     the catalog's sources of one kind, for a job matrix
    health-data-registry ingest <source> [--years Y] [--scheduled] [--unread] [--no-store]

A source's kind is read from its catalog entry, so a new source of an existing kind needs no code and no workflow:

    harvest    DOI-published conference abstracts (type doi) and PubMed records (type eutils)
    lookup     the OpenAlex works behind records other private stores hold (type openalex, openalex_harvest.py)
    listing    a paged listing of item pages, into a private store
    fill       a private store of records, read a partition at a time
    dashboard  a dashboard the publisher overwrites (`history`)

`ingest-jobs keep` lists the sources read live, and `ingest` on one saves its intermediate and mart tables
(kept_live.py), never a raw response, so it uses neither the checkpoint nor the crawl state.

**One host, everyone.** The private fill's jobs run one at a time, and so do the other jobs that read the same
sites as it does (their workflows' group); not every job that reads a publisher is in that group. All of them share one
private dataset per owner, health-data-registry-ops-host-state (``HostState``): the time of the last request to each
host, and its refusals. A 401, 403 or block page is written there and no job asks that
host for anything for ``source.fetching.refused_wait_hours``; a 429 that comes again after one back-off leaves the
host until the next day.

**List first, then only what isn't held** (``ListedFirst``, a private store of records). The listing page is read once a run and
the file links it holds are saved (address, link text, when first listed). A file already saved under the same address
is not asked for again when the address names its edition (``fetching.version_params``); one that doesn't is asked for
conditionally. A run reads every file it needs; each is saved as it arrives, so one that stops is carried on by the
next. Nothing here removes a stored copy.

A run restores the source's private stores and its crawl state from private Hugging Face datasets, reads, and sends
back what it saved, during the run as well as at the end, each dataset in one commit (``commit_folder``). A
publisher error leaves the crawl unfinished: it is tried
again in the same run after the configured waits, and again by the next run, from where it stopped
(checkpoint.py). It reads HF_TOKEN.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sys
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Final
from urllib.parse import parse_qsl, unquote, urlsplit

from health_data_registry import __version__, checkpoint, history, naming, private
from health_data_registry.access import (
    STOPS_ENV,
    NotModified,
    ScopeRefused,
    atomic_write,
    conditional,
    normalise,
    record_stop,
    redact_url,
    stopped_until,
)
from health_data_registry.adapters import capabilities
from health_data_registry.landing import Crawling, ingestion
from health_data_registry.registry import Dataset, Registry
from health_data_registry.retries import REFUSED_TITLE
from health_data_registry.store import RawFetch

KINDS: Final = ("harvest", "lookup", "listing", "fill", "dashboard")
ALL: Final = "all"
KEEP: Final = "keep"  # the sources read live, whose intermediate and mart tables are saved (kept_live.py)
STORE_FILES: Final = ["*.jsonl", "*.manifest.json"]
# The page pictures beside them (page_pictures.py; its UPLOADED and RESTORED, which a test holds equal).
PAGE_UPLOADS: Final = "pages/*"
PAGE_RECORDS: Final = "pages/*.page.json"
# What of a lake is the crawl's state: its checkpoints and the fetch log that keeps the pace. The saved bytes are
# each store's raw folder (Storage._raw).
STATE_FILES: Final = ["private/_crawl/**", "fetch_log/**", "crawl_state/**"]
# The listing crawl's own saved bytes, and the item records that name them (listing.py, under private/_crawl/).
CRAWL_RAW: Final = f"private/_crawl/{private.RAW_DIR}/*"
CRAWL_ITEMS: Final = "private/_crawl/**/items/*"
HOST_STATE: Final = "host-state"  # the ops dataset the jobs share (HostState)
# What a link names when it is a file rather than a page (the types the document watch reads, and archives).
FILE_TYPES: Final = frozenset({"pdf", "xls", "xlsx", "csv", "zip", "doc", "docx", "ppt", "pptx", "rtf"})
# What one commit carries. The Hub documents no hard limit on a commit's files, and a 60 s timeout on its request
# (https://huggingface.co/docs/hub/storage-limits). These are the largest batch huggingface_hub 2.7.0's own folder
# upload sends (_upload_pipeline.COMMIT_SIZE_SCALE and REGULAR_CONTENT_BYTES_BUDGET).
COMMIT_MAX_FILES: Final = 1000
COMMIT_MAX_BYTES: Final = 100 * 1024 * 1024
# The answers a commit is sent again after (with timeouts, network errors and dropped connections, in
# _commit_wait), and the waits: huggingface_hub.utils.http_backoff's own defaults.
# HfApi.create_commit, unlike upload_folder, doesn't try again by itself.
COMMIT_RETRY_STATUSES: Final = frozenset({408, 429, 500, 502, 503, 504})
COMMIT_RETRY_WAITS_S: Final = (1.0, 2.0, 4.0, 8.0, 8.0)


class IngestRefused(ValueError):
    """The run can't start. The message is for the maintainer."""


def kind_of(ds: Dataset) -> str | None:
    entry = ds.entry
    if capabilities(entry).looks_up_stores:
        return "lookup"
    if capabilities(entry).runner == "harvest":
        return "harvest"
    if entry.history is not None and not history.of_report_files(entry):
        return "dashboard"
    if entry.private_store == "records":
        return "fill"
    if entry.private_store == "rows" and getattr(entry.source.config(), "shape", None) == "listing":
        return "listing"
    return None


def _lookup_members(registry: Registry, ds: Dataset) -> list[Dataset]:
    from health_data_registry import openalex_harvest

    filler = getattr(ds.entry.source.config(), "store_of", None)
    return openalex_harvest.stores(registry, ds if filler is None else registry.get(filler))


def members(registry: Registry, ds: Dataset) -> list[Dataset]:
    """The sources one run writes: a listing's stores are filled together, by the first of them; a lookup's by
    the one whose entry names the seeds."""
    if kind_of(ds) == "lookup":
        return _lookup_members(registry, ds)
    if kind_of(ds) != "listing":
        return [ds]
    from health_data_registry.private_listing import group

    return group(registry, ds)


def name_of(ds: Dataset) -> str:
    """How a job names a source: a conference by its key, anything else by its id."""
    return (ds.entry.source.conference if kind_of(ds) == "harvest" else None) or ds.id


def dataset(registry: Registry, name: str) -> Dataset:
    """The source a job name or a source id means."""
    return next((ds for ds in registry if name_of(ds) == name), None) or registry.get(name)


def jobs(registry: Registry, kind: str, *, scheduled: bool = False) -> list[str]:
    """The catalog's sources of one kind, one per run, by job name. A schedule leaves out a blocked source."""
    if kind == KEEP:
        from health_data_registry.kept_live import live_sources

        return live_sources(registry)
    if kind not in KINDS:
        raise IngestRefused(f"{kind!r} is not a kind of ingest; choose one of {', '.join(KINDS)}")
    found = []
    for ds in registry:
        rule = ds.entry.history
        if kind_of(ds) != kind or (scheduled and rule is not None and rule.blocked):
            continue
        if members(registry, ds)[0].id == ds.id:
            found.append(name_of(ds))
    return sorted(found)


def unread_jobs(registry: Registry, lake: Path, names: Sequence[str]) -> list[str]:
    """Those of these private-store jobs with a part no answer could use, told from the stores' manifests alone."""
    return [n for n in names if any(_unread(lake, s) for s in members(registry, dataset(registry, n)))]


def _unread(lake: Path, ds: Dataset) -> bool:
    from huggingface_hub.errors import HfHubHTTPError

    from health_data_registry.private_fill import parts

    try:
        got = private.read_summary(lake, ds)
    except (HfHubHTTPError, OSError, ValueError, private.PrivateRefused):
        return True  # not created yet or not reached: the job itself says which
    if got is None:
        return True
    if ds.entry.history is not None:  # dated reads, not one partition per declared part
        return False
    have = {str(m.get("partition")) for m in got.manifests}
    return any(p.name not in have for p in parts(ds))


def commit_folder(
    api: Any,
    repo_id: str,
    folder: Path,
    allow: Sequence[Sequence[str]],
    ignore: Sequence[str] = ("*.tmp",),
    *,
    skip: frozenset[str] | set[str] = frozenset(),
    sleep: Callable[[float], None] = time.sleep,
) -> list[str]:
    """Send a folder's files to a private dataset (the caller has checked it is one) in as few commits as can be,
    and say which were offered. The Hub's client leaves out a file the dataset already holds unchanged.

    ``upload_folder`` commits in batches of the files it walks, so a few new files spread among thousands held
    already made a commit per batch, and the Hub limits commits. Here it is one commit, split only above the bounds,
    in the order of ``allow``'s groups: what a later group names is never sent before what an earlier one does."""
    from huggingface_hub.utils._paths import DEFAULT_IGNORE_PATTERNS, filter_repo_objects

    held = sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file())
    left_out = [*ignore, *DEFAULT_IGNORE_PATTERNS]
    names = list(
        dict.fromkeys(  # a file goes with the first group that names it
            name
            for group in allow
            for name in filter_repo_objects(held, allow_patterns=list(group), ignore_patterns=left_out)
            if name not in skip
        )
    )
    batch: list[str] = []
    size = 0
    for name in names:
        bytes_of = (folder / name).stat().st_size
        if batch and (len(batch) == COMMIT_MAX_FILES or size + bytes_of > COMMIT_MAX_BYTES):
            _commit(api, repo_id, folder, batch, sleep)
            batch, size = [], 0
        batch.append(name)
        size += bytes_of
    if batch:
        _commit(api, repo_id, folder, batch, sleep)
    return names


def _commit(
    api: Any, repo_id: str, folder: Path, names: Sequence[str], sleep: Callable[[float], None]
) -> None:
    """One commit of these files, or, when a commit of them never finishes, their halves in order."""
    if _taken(api, repo_id, folder, names, sleep):
        return
    half = len(names) // 2
    print(f"the Hub still didn't take a commit of {len(names)} files; sending it in two")
    _commit(api, repo_id, folder, names[:half], sleep)
    _commit(api, repo_id, folder, names[half:], sleep)


def _taken(
    api: Any, repo_id: str, folder: Path, names: Sequence[str], sleep: Callable[[float], None]
) -> bool:
    """Send one commit, again after each wait while that can help; False when it is worth sending in halves."""
    from huggingface_hub import CommitOperationAdd

    waits = list(COMMIT_RETRY_WAITS_S)
    while True:
        # Made anew each time: a sent-again commit asks the Hub afresh what it already holds, so one that had
        # landed before its answer was lost isn't made twice.
        operations = [CommitOperationAdd(path_in_repo=n, path_or_fileobj=str(folder / n)) for n in names]
        try:
            api.create_commit(
                repo_id=repo_id, repo_type="dataset", operations=operations, commit_message="ingest"
            )
            return True
        except Exception as e:  # only a passing Hub error is tried again, anything else raises
            wait = _commit_wait(e, waits[0] if waits else 0)
            # A commit too big to finish in time fails every time, so once the waits are spent it is sent in
            # halves. That can't help a rate limit or a single file.
            halve = not waits and len(names) > 1 and _status(e) != 429
            if wait is None or not (waits or halve):
                raise
            if halve:
                return False
            waits.pop(0)
            print(f"the Hub didn't take a commit ({type(e).__name__}); sending it again in {wait:.0f} s")
            sleep(wait)


def _status(error: Exception) -> int | None:
    return getattr(getattr(error, "response", None), "status_code", None)


def _commit_wait(error: Exception, backoff_s: float) -> float | None:
    """How long to wait before sending a commit again, or None when sending it again won't help."""
    from huggingface_hub.utils._http import parse_ratelimit_headers

    status = _status(error)
    if (
        status is None
    ):  # no answer at all: what http_backoff retries, by name, whichever httpx the client uses
        kinds = {c.__name__ for c in type(error).__mro__}
        return backoff_s if kinds & {"TimeoutException", "NetworkError", "RemoteProtocolError"} else None
    if status not in COMMIT_RETRY_STATUSES:
        return None
    headers = getattr(getattr(error, "response", None), "headers", None) or {}
    if status == 429:  # wait until the Hub's limit resets, as its own client does
        limit = parse_ratelimit_headers(headers)
        if limit is not None and limit.remaining == 0:
            return float(limit.reset_in_seconds) + 1
    after = str(headers.get("retry-after", "")).strip()
    return float(after) + 1 if after.isdigit() else backoff_s


@dataclass
class Storage:
    """One source's private datasets: its stores (one per member) and its crawl state."""

    api: Any
    lake: Path
    stores: list[str]  # member source ids
    state: str  # the dataset that holds the crawl state
    reads: list[str] = field(default_factory=list)  # other sources' stores the run reads and never writes
    named_raw: bool = False  # restore only the saved answers a checkpoint names, never every one ever saved
    # Saved bytes and item records the state dataset is known to hold, each with its modification time then. One
    # not written since is not read or offered again; every other file is offered each time.
    held: dict[str, int] = field(default_factory=dict)

    def _repo(self, repo_id: str) -> str:
        return naming.assert_private(self.api, repo_id)  # before every read and write

    def _store_repo(self, source_id: str) -> str:
        return self._repo(naming.private_dataset(source_id, naming.private_owner()))

    def _raw(self) -> list[str]:
        return [f"private/{s}/{private.RAW_DIR}/*" for s in self.stores]

    def restore(self) -> None:
        """The crawl state with the saved bytes its checkpoints name, so a restart asks for nothing twice."""
        self._state([*STATE_FILES, *([] if self.named_raw else self._raw())])
        if self.named_raw and (named := self._named_raw()):
            self._state(named)
        for source_id in [*self.stores, *self.reads]:
            self.api.snapshot_download(
                self._store_repo(source_id),
                repo_type="dataset",
                local_dir=private.area(self.lake, source_id),
                allow_patterns=[*STORE_FILES, PAGE_RECORDS],
            )

    def _state(self, allow: list[str]) -> None:
        before = self._data_on_disk()
        self.api.snapshot_download(
            self._repo(self.state), repo_type="dataset", local_dir=self.lake, allow_patterns=allow
        )
        # Only what the download brought: a file already here may be one an earlier run never sent.
        self.held |= {n: at for n, at in self._data_on_disk().items() if before.get(n) != at}

    def _data_on_disk(self) -> dict[str, int]:
        """The files a checkpoint names (saved bytes, item records), each with its modification time."""
        patterns = [*self._raw(), CRAWL_RAW, CRAWL_ITEMS]
        return {
            path.relative_to(self.lake).as_posix(): path.stat().st_mtime_ns
            for pattern in patterns
            for path in self.lake.glob(pattern)
            if path.is_file() and path.suffix != ".tmp"
        }

    def _named_raw(self) -> list[str]:
        units = self.lake / "crawl_state" / "units"
        shas = {
            unit["sha256"]
            for path in units.glob("*/*.json")
            for unit in _read_json(path).get("units", {}).values()
        }
        return [f"private/{s}/{private.RAW_DIR}/{sha}" for s in self.stores for sha in sorted(shas)]

    def save(self) -> None:
        """The stores, then the crawl state in one commit: saved bytes, then the item records that name them, then
        the checkpoints. Split or not, a checkpoint never names what isn't sent yet."""
        for source_id in self.stores:
            folder = private.area(self.lake, source_id)
            if folder.is_dir():
                commit_folder(
                    self.api, self._store_repo(source_id), folder, [STORE_FILES], ["raw/*", "*.tmp"]
                )
        now = self._data_on_disk()
        groups = [[*self._raw(), CRAWL_RAW], [CRAWL_ITEMS], STATE_FILES]
        skip = {name for name, at in now.items() if self.held.get(name) == at}
        sent = commit_folder(self.api, self._repo(self.state), self.lake, groups, skip=skip)
        self.held |= {name: now[name] for name in sent if name in now}

    def save_pages(self) -> None:
        """The page pictures and their records, each store's own."""
        for source_id in self.stores:
            folder = private.area(self.lake, source_id)
            if any(folder.glob(PAGE_UPLOADS)):
                commit_folder(self.api, self._store_repo(source_id), folder, [[PAGE_UPLOADS]])


def storage(api: Any, lake: Path, ds: Dataset, stores: Sequence[Dataset], cfg: Crawling) -> Storage:
    job = cfg.state_datasets.get(ds.id) or f"ingest-{naming.source_slug(ds.id)}"
    state = naming.ops_dataset(job, naming.private_owner())
    # A lookup's answers are replayed only for units not yet stored, and pages of works are large.
    return Storage(api, lake, [m.id for m in stores], state, named_raw=kind_of(ds) == "lookup")


def _read_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        found = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return {}
    return found if isinstance(found, dict) else {}


def _run_id() -> str:
    """One attempt of one workflow run: a re-run reads its listing pages again."""
    run = os.environ.get("GITHUB_RUN_ID")
    return f"{run}.{os.environ.get('GITHUB_RUN_ATTEMPT', '1')}" if run else uuid.uuid4().hex


@dataclass
class HostState:
    """What every job that reads a source's hosts shares, under ``lake/hosts/<host>/`` and one private dataset.

    Everything under ``hosts/`` is only ever added, a file of its own for each refusal (``stops/``) and each listing
    page a run read (``listings/``), so jobs that overlap can't undo each other. The pace file is the one that
    changes, and is sent back only when this job changed it."""

    lake: Path
    hosts: tuple[str, ...]  # the source's own host first, then every other it reads
    api: Any = None
    run: str = field(default_factory=_run_id)
    restored: dict[str, bytes] = field(default_factory=dict)  # each pace file as downloaded

    @classmethod
    def of(cls, lake: Path, ds: Dataset, api: Any = None) -> HostState:
        own = ds.entry.source.host
        return cls(lake, (own, *sorted(ds.entry.source.hosts - {own})), api)

    @property
    def host(self) -> str:
        return self.hosts[0]

    def _repo(self) -> str:
        return naming.assert_private(self.api, naming.ops_dataset(HOST_STATE, naming.private_owner()))

    def _pace(self, host: str) -> bytes | None:
        path = self.lake / "crawl_state" / "pace" / f"{host}.json"
        return path.read_bytes() if path.is_file() else None

    def restore(self) -> None:
        if self.api is None:
            return
        wanted = [p for h in self.hosts for p in (f"hosts/{h}/*", f"crawl_state/pace/{h}.json")]
        self.api.snapshot_download(
            self._repo(), repo_type="dataset", local_dir=self.lake, allow_patterns=wanted
        )
        self.restored = {h: pace for h in self.hosts if (pace := self._pace(h)) is not None}

    def save(self) -> None:
        if self.api is None:
            return
        changed = [h for h in self.hosts if self._pace(h) != self.restored.get(h)]
        if not changed and not (self.lake / "hosts").is_dir():
            return
        wanted = [*(f"hosts/{h}/*" for h in self.hosts), *(f"crawl_state/pace/{h}.json" for h in changed)]
        commit_folder(self.api, self._repo(), self.lake, [wanted])

    def _listing_path(self, url: str) -> Path:
        key = hashlib.sha256(redact_url(url).encode()).hexdigest()[:24]
        return self.lake / "hosts" / self.host / "listings" / self.run / f"{key}.json"

    def listing(self, url: str) -> RawFetch | None:
        """The listing page as this run already read it, so another source's job doesn't ask again."""
        found = _read_json(self._listing_path(url))
        if not found:
            return None
        path = self.lake / "hosts" / self.host / "listings" / "bytes" / found["sha256"]
        if not path.is_file() or hashlib.sha256(content := path.read_bytes()).hexdigest() != found["sha256"]:
            return None
        return RawFetch(
            redact_url(url), content, found["sha256"], datetime.fromisoformat(found["retrieved_at"])
        )

    def keep_listing(self, url: str, got: RawFetch) -> None:
        folder = self.lake / "hosts" / self.host / "listings" / "bytes"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / got.sha256).write_bytes(got.content)
        found = {"sha256": got.sha256, "retrieved_at": got.retrieved_at.isoformat()}
        atomic_write(self._listing_path(url), json.dumps(found, sort_keys=True) + "\n")


@dataclass
class Files:
    """What one source holds of its publisher's files, by address (``crawl_state/files/<source>.json``, in its
    private state), and the links its listing pages give (``crawl_state/links/<source>.json``)."""

    lake: Path
    ds: Dataset

    def __post_init__(self) -> None:
        self.path = self.lake / "crawl_state" / "files" / f"{self.ds.id}.json"
        self.raw = private.area(self.lake, self.ds.id) / private.RAW_DIR
        held = _read_json(self.path)
        self.files: dict[str, dict[str, Any]] = held.get("files", {})
        self.complete_on: str | None = held.get("complete_on")
        self.complete_with: str | None = held.get("complete_with")  # the release that made that pass
        self._from_the_store()

    def _from_the_store(self) -> None:
        """A file the stored partitions were read from is held, though read before this index was kept."""
        for manifest in sorted(private.area(self.lake, self.ds.id).glob(f"*{private.MANIFEST_SUFFIX}")):
            for page in _read_json(manifest).get("pages", []):
                if _is_file(page["url"]) and (self.raw / page["sha256"]).is_file():
                    self.files.setdefault(
                        page["url"], {"sha256": page["sha256"], "retrieved_at": page["retrieved_at"]}
                    )

    def _write(self) -> None:
        doc = {"files": self.files, "complete_on": self.complete_on, "complete_with": self.complete_with}
        atomic_write(self.path, json.dumps(doc, sort_keys=True) + "\n")

    def held(self, url: str) -> tuple[dict[str, Any], RawFetch] | None:
        """The saved copy of this address, when its bytes are here and unchanged."""
        entry = self.files.get(redact_url(url))
        if entry is None or not (path := self.raw / entry["sha256"]).is_file():
            return None
        content = path.read_bytes()
        if hashlib.sha256(content).hexdigest() != entry["sha256"]:
            return None
        at = datetime.fromisoformat(entry["retrieved_at"])
        return entry, RawFetch(redact_url(url), content, entry["sha256"], at)

    def stands(self, url: str, entry: dict[str, Any]) -> bool:
        """Whether the saved copy is used with no request: its address names the edition, or it was asked about
        within the source's recheck days."""
        rule = self.ds.entry.source.fetching
        query = parse_qsl(urlsplit(url).query, keep_blank_values=True)
        if any(name in rule.version_params for name, _ in query):
            return True
        checked = entry.get("checked_at")
        since = timedelta(days=rule.recheck_days)
        return checked is not None and datetime.now(UTC) - datetime.fromisoformat(checked) <= since

    def keep(self, url: str, got: RawFetch) -> None:
        private.write_raw_private(self.lake, self.ds, [got])  # the bytes first ...
        self.files[redact_url(url)] = {
            "sha256": got.sha256,
            "retrieved_at": got.retrieved_at.isoformat(),
            "checked_at": datetime.now(UTC).isoformat(),
            "etag": got.etag,
            "last_modified": got.last_modified,
        }
        self._write()  # ... the index last

    def checked(self, url: str) -> None:
        self.files[redact_url(url)]["checked_at"] = datetime.now(UTC).isoformat()
        self._write()

    def listed(self, listing: str, content: bytes) -> None:
        """Save every file link a listing page holds: its address, its link text and when it was first listed."""
        path = self.lake / "crawl_state" / "links" / f"{self.ds.id}.json"
        before = _read_json(path)
        first = {x["url"]: x["listed_at"] for links in before.values() for x in links}
        today = datetime.now(UTC).date().isoformat()
        links = [
            {"url": url, "text": text, "listed_at": first.get(url, today)}
            for url, text in _file_links(content, listing)
        ]
        if links != before.get(listing):
            atomic_write(path, json.dumps({**before, listing: links}, sort_keys=True) + "\n")

    def settled(self) -> str | None:
        """The date of the last pass that read everything, while the next one isn't due. A new release reads again:
        it may read a source differently, and files already held cost no request."""
        rule = self.ds.entry.source.fetching
        if self.complete_on is None or self.complete_with != __version__:
            return None
        age = datetime.now(UTC).date() - date.fromisoformat(self.complete_on)
        return self.complete_on if age.days <= rule.recheck_days else None

    def complete(self) -> None:
        self.complete_on = datetime.now(UTC).date().isoformat()
        self.complete_with = __version__
        self._write()


def _is_file(url: str) -> bool:
    name = unquote(urlsplit(url).path).rsplit("/", 1)[-1]
    return "." in name and name.rsplit(".", 1)[-1].lower() in FILE_TYPES


def _file_links(content: bytes, base: str) -> Iterator[tuple[str, str]]:
    from health_data_registry.adapters.html import parse_html

    if not content.lstrip().startswith(b"<"):
        return
    try:
        root = parse_html(content)
    except ValueError:  # too large to parse here: the adapter that reads it says so
        return
    seen: set[str] = set()
    for el in root.iter():
        if el.tag != "a" or "href" not in el.attrs:
            continue
        try:
            url = redact_url(normalise(el.attrs["href"], base))
        except ScopeRefused:
            continue
        if url not in seen and _is_file(url):
            seen.add(url)
            yield url, " ".join(el.text().split())


class ListedFirst:
    """The getter of a private store's fill: a listing page is read once a run, and a file already held isn't asked
    for again. Every other page goes to `pages`, which saves and replays it (checkpoint.py)."""

    def __init__(self, ds: Dataset, pages: Any, fresh: Any, files: Files, host: HostState) -> None:
        self.ds, self.pages, self.fresh, self.files, self.host = ds, pages, fresh, files, host
        config = ds.entry.source.config()
        declared = [ds.entry.source.api_url, *getattr(config, "item_pages", [])]
        self.listings = {*declared, *map(normalise, declared)}  # as declared, or as the adapter normalises it

    def has(self, url: str, *args: Any, **kwargs: Any) -> bool:
        """Whether this answers with no request, so it takes no turn at the pace."""
        if _is_file(url):
            found = self.files.held(url)
            return found is not None and self.files.stands(url, found[0])
        if url in self.listings:
            return self.host.listing(url) is not None
        return bool(self.pages.has(url, *args, **kwargs))

    def __call__(self, url: str, *args: Any, **kwargs: Any) -> RawFetch:
        if _is_file(url):
            return self._file(url)
        if url in self.listings:
            return self._listing(url)
        got: RawFetch = self.pages(url, *args, **kwargs)
        return got

    def _listing(self, url: str) -> RawFetch:
        got = self.host.listing(url)
        if got is None:
            got = self.fresh(url)
            self.host.keep_listing(url, got)
        self.files.listed(url, got.content)
        return got

    def _file(self, url: str) -> RawFetch:
        found = self.files.held(url)
        if found is not None and self.files.stands(url, found[0]):
            return found[1]
        entry = found[0] if found else {}
        try:
            with conditional(entry.get("etag"), entry.get("last_modified")):
                got: RawFetch = self.fresh(url)
        except NotModified:
            if found is None:
                raise
            self.files.checked(url)
            return found[1]
        self.files.keep(url, got)
        return got

    def for_source(self, source: Any) -> ListedFirst:
        def bound(get: Any) -> Any:
            bind = getattr(get, "for_source", None)
            return bind(source) if callable(bind) else get

        return ListedFirst(self.ds, bound(self.pages), bound(self.fresh), self.files, self.host)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.pages, name)


@contextmanager
def _minding(host: HostState, ds: Dataset) -> Iterator[None]:
    """While the body reads: every fetcher refuses a stopped host, and a refusal is recorded."""
    from health_data_registry.crawl import REFUSALS

    hours = ds.entry.source.fetching.refused_wait_hours
    before = os.environ.get(STOPS_ENV)
    os.environ[STOPS_ENV] = str(host.lake)
    token = REFUSALS.set(lambda name, status: record_stop(host.lake, name, hours=hours, status=status))
    try:
        yield
    finally:
        REFUSALS.reset(token)
        if before is None:
            os.environ.pop(STOPS_ENV, None)
        else:
            os.environ[STOPS_ENV] = before


def _refused_already(job: Job) -> str | None:
    """The line a run says when its host is still left alone; nothing is asked of it."""
    source = job.ds.entry.source
    until = stopped_until(source.host, root=job.lake)
    if until is None:
        return None
    return (
        f"FAIL {job.ds.id}: a refusal; nothing is asked of its host until {until}, and nothing was asked now"
    )


# Titles of the annotations the weekly crawl report reads (scripts/crawl_slo.py): a job that passed having read only
# part of its source, or nothing of it, and (retries.REFUSED_TITLE) a refusal, which the hourly retry leaves alone.
PARTIAL_TITLE: Final = "Partial read"
NOTHING_TITLE: Final = "Nothing read"


def _partial(line: str) -> str:
    return f"::notice title={PARTIAL_TITLE}::{line}"


def _nothing(line: str) -> str:
    return f"::notice title={NOTHING_TITLE}::{line}"


def _refusal_said() -> None:
    print(f"::error title={REFUSED_TITLE}::a refusal; nothing more is asked of that host for now")


def _say_if_stopped(source_host: str, lake: Path) -> None:
    """A run that met a refusal only while picturing, or on the notes tab, says so like any other."""
    if stopped_until(source_host, root=lake) is not None:
        _refusal_said()


def _said_and_failed(line: str) -> int:
    print(line, file=sys.stderr)
    _summary([line])
    return 1


def _ended_before_asking(job: Job, held: Storage | None, host: HostState) -> int | None:
    """The run's exit code when nothing is to be asked: a stored copy that is all read (--unread), or a host still
    left alone after a refusal. None: go on."""
    if job.unread and held is not None and not private.unread_partitions(job.lake, job.ds):
        note = f"{job.ds.id}: every partition of the stored copy is read, so nothing was asked for"
        _say([_nothing(note)])  # no pull, whether the daily look or the fill after a deploy
        return 0
    host.restore()  # after the source's state, whose copy of the pace is older
    job.host = host
    if (said := _refused_already(job)) is None:
        return None
    if job.scheduled and kind_of(job.ds) == "fill":
        # A later day of the month's fill: nothing is asked, so it is no new failure; the report counts it unread.
        _say([_nothing(said.removeprefix("FAIL "))])
        return 0
    _refusal_said()
    return _said_and_failed(said)


@dataclass
class Run:
    """One attempt: whether the crawl finished, and what to say about it."""

    done: bool
    said: list[str]
    failed: str | None = None  # why it didn't finish, when a publisher or a check stopped it
    # Every page was asked for, though some couldn't be read: the next run asks for them all afresh, since a saved
    # page that can't be read would otherwise be read again, unchanged, every time.
    asked_all: bool = False
    spent: bool = False  # the job's request limit is used up, so nothing more is asked
    paused: bool = (
        False  # a lookup's allowance is used up: the next run carries on, and this one did not fail
    )


Reader = Callable[["Job", checkpoint.Crawl], Run]


@dataclass
class Job:
    registry: Registry
    lake: Path
    ds: Dataset
    cfg: Crawling
    years: str | None = None
    unread: bool = (
        False  # run only when the restored store holds less than this code reads (a store of records)
    )
    scheduled: bool = False
    max_requests: int | None = None  # one listing slice; None: the config's
    get: Any = None  # tests pass a fake; else the polite getter
    host: HostState | None = None  # what the jobs reading this source's host share (set by ingest)
    requests_sent: int = 0  # by every attempt so far; the limit holds for the whole job
    telemetry: Any = None  # a lookup's counts, over every attempt (openalex_harvest.Telemetry)
    # A dashboard run's page keeper, and the getter for its notes tab (None: the publisher is asked nothing more).
    pages: tuple[Any, Any] | None = None
    unread_years: set[int] = field(
        default_factory=set
    )  # a listing year that failed and is not yet read whole


def _polite(job: Job, pictures: Any = None) -> Any:
    from health_data_registry.crawl import fetcher, shared_robots
    from health_data_registry.store import FetchLog

    if job.get is not None:
        return job.get
    log = FetchLog(job.lake, job.ds.id)
    more = {} if pictures is None else {"pictures": pictures}
    return fetcher(job.registry, log, robots=shared_robots(job.registry), **more)


def _keeper(job: Job) -> Any:
    """What keeps a picture of each Tableau tab this run reads (page_pictures.py); None for any other source."""
    if job.ds.entry.source.tableau is None:
        return None
    from health_data_registry.page_pictures import PageKeeper

    return PageKeeper(job.lake, job.ds)


def _harvest_years(job: Job) -> list[int | None]:
    sups = sorted(job.ds.entry.source.supplements, key=lambda s: s.year)
    if job.years is None:
        return [None]  # the latest catalogued year
    if job.years == ALL:
        return [s.year for s in sups if s.verified]  # an unverified route is only ever sampled
    if not job.years.isdigit():
        raise IngestRefused(f"--years is a year or `{ALL}` for {job.ds.id}, not {job.years!r}")
    # One year asked of every conference: one that doesn't list it has nothing to do.
    return [s.year for s in sups if s.year == int(job.years)]


def _by_year(
    years: Sequence[int | None], read: Callable[[int | None], Any], refused: tuple[type[Exception], ...]
) -> Run:
    """Harvest a year at a time, stopping at the first year a publisher or a check refuses."""
    run = Run(done=True, said=[])
    for year in years:
        try:
            summary = read(year)
        except refused as e:
            return Run(False, run.said, failed=getattr(e, "message", str(e)))
        run.said += summary.lines()
    return run


def _pubmed(job: Job, crawl: checkpoint.Crawl) -> Run:
    from health_data_registry import eutils_harvest
    from health_data_registry.adapters.eutils import EutilsLayoutError
    from health_data_registry.fetch import FetchRefused

    get = crawl.wrap(
        job.get if job.get is not None else eutils_harvest.getter(job.registry, job.lake, job.ds)
    )
    try:
        asked = eutils_harvest.years(job.ds, job.years)
        if job.years is None:  # then the years stored under an earlier term or record shape, newest first
            older = reversed(eutils_harvest.outdated_years(job.lake, job.ds))
            asked = [*reversed(asked), *(y for y in older if y not in asked)]
    except eutils_harvest.HarvestRefused as e:
        raise IngestRefused(str(e)) from e
    refused = (eutils_harvest.HarvestRefused, EutilsLayoutError, FetchRefused)
    if not asked:
        first = eutils_harvest.config(job.ds).first_year
        return Run(True, [f"{job.ds.id}: nothing to read for {job.years}; this source starts in {first}"])

    since = crawl.began if job.years == ALL else None

    def read(year: int | None) -> Any:
        return eutils_harvest.harvest(job.registry, job.lake, job.ds, int(year or 0), get=get, since=since)

    def sweep() -> list[str]:  # the weekly run reads recent years: fetch notices elsewhere too
        if job.years is not None:
            return []
        return eutils_harvest.sweep_retractions(job.registry, job.lake, job.ds, get=get)

    return _each_year(job, crawl, asked, read, sweep, refused)


# This many years failing one after another is the service, not a year.
_YEARS_DOWN: Final = 3
# Refusals that are about us or the whole host: nothing more is asked in this run.
_STOP_CODES: Final = ("blocked", "host_stopped", "rate_limited")


def _each_year(
    job: Job,
    crawl: checkpoint.Crawl,
    asked: Sequence[int],
    read: Callable[[int], Any],
    sweep: Callable[[], list[str]],
    refused: tuple[type[Exception], ...],
) -> Run:
    """Every year asked, one that fails reported and the rest still read, then the notice sweep."""
    said: list[str] = []
    failed: list[str] = []
    in_a_row = 0
    for year in asked:
        try:
            said += read(year).lines()
            in_a_row = 0
        except refused as e:
            why = str(getattr(e, "message", e))
            failed.append(f"{year} ({why})")
            said.append(f"::warning::{job.ds.id} {year}: {why}")
            in_a_row += 1
            if crawl.blocked or getattr(e, "code", None) in _STOP_CODES or in_a_row == _YEARS_DOWN:
                return Run(False, said, failed=f"stopped after {failed[-1]}")
    try:
        said += sweep()
    except refused as e:
        failed.append(f"the notice sweep ({getattr(e, 'message', e)})")
    if not failed:
        return Run(True, said)
    return Run(False, said, failed=f"not read: {'; '.join(failed)}")


def _harvest(job: Job, crawl: checkpoint.Crawl) -> Run:
    if capabilities(job.ds.entry).selects_by_term:
        return _pubmed(job, crawl)
    from health_data_registry import doi_harvest
    from health_data_registry.adapters.doi_abstracts import ApiLayoutError
    from health_data_registry.fetch import FetchRefused

    get = crawl.wrap(job.get if job.get is not None else doi_harvest.getter(job.registry, job.lake, job.ds))
    conference = str(job.ds.entry.source.conference)
    return _by_year(
        _harvest_years(job),
        lambda year: doi_harvest.harvest(job.registry, job.lake, conference, year=year, get=get, enrich=True),
        (doi_harvest.HarvestRefused, ApiLayoutError, FetchRefused),
    )


def _listing(job: Job, crawl: checkpoint.Crawl) -> Run:
    from health_data_registry.private_listing import crawl_into_private

    years = None
    if job.years:
        first, _, last = job.years.partition("-")
        years = range(int(first), int(last or first) + 1)
    limit = job.cfg.listing_max_requests if job.max_requests is None else job.max_requests
    result = crawl_into_private(
        job.registry,
        job.lake,
        job.ds.id,
        years,
        get=crawl.wrap(_polite(job), replay=False),
        max_requests=limit - job.requests_sent,
    )
    job.requests_sent += result.requests or 0
    for year in result.years:
        if year.complete:
            job.unread_years.discard(year.year)
        elif year.code != "slice_spent":
            job.unread_years.add(year.year)
    # A retry on a small remainder can run out before it reaches the page that failed: that is no finished slice.
    done = result.ok and not job.unread_years
    failed = None if done else "a year was not stored"
    return Run(done=done, said=result.lines(), failed=failed, spent=job.requests_sent >= limit)


def _fill(job: Job, crawl: checkpoint.Crawl) -> Run:
    from health_data_registry.private_fill import fill

    dashboard = kind_of(job.ds) == "dashboard"
    # A dashboard's read is one dated reading of the screen: a saved one is never read again as a later day's.
    keeper = _keeper(job)
    polite = _polite(job, keeper)
    get: Any = crawl.wrap(polite, replay=not dashboard and private.keeps_raw(job.ds))
    files = None
    if not dashboard and private.keeps_raw(job.ds) and job.host is not None:
        files = Files(job.lake, job.ds)
        if job.scheduled and (on := files.settled()) is not None:
            note = f"everything was read on {on}, so no read is due yet; nothing was fetched"
            return Run(True, [_nothing(note)])
        get = ListedFirst(job.ds, get, crawl.wrap(polite, replay=False), files, job.host)
    summary = fill(job.lake, job.ds, get, if_due=job.ds.entry.history is not None and job.scheduled)
    if keeper is not None and summary.not_due is None:  # the pictures wait until the rows are stored (_pages)
        job.pages = (keeper, polite if summary.failed is None else None)
    return _fill_outcome(job, summary, files)


def _fill_outcome(job: Job, summary: Any, files: Files | None) -> Run:
    """What one fill came to: what to say, and whether it is finished or failed."""
    if summary.not_due is not None:
        return Run(True, [f"last read {summary.not_due}, so no read is due yet; nothing was fetched"])
    said = [f"{len(summary.written)} partitions stored, {summary.rows} records"]
    said += [f"::warning::{job.ds.id}: {w}" for w in summary.warnings]
    if summary.failed is not None:
        return Run(False, said, failed=f"stopped at partition {summary.failed}: {summary.reason}")
    if files is not None:  # every page and file was asked for, read or not
        files.complete()
    if summary.unread:
        said += [f"::warning::{job.ds.id}: {n} couldn't be read: {why}" for n, why in summary.unread.items()]
        failed = f"{len(summary.unread)} partitions couldn't be read ({', '.join(summary.unread)})"
        return Run(False, said, failed=failed, asked_all=True)
    if summary.stale is not None:  # no marts either: they run the same models
        return Run(False, said, failed=summary.stale, asked_all=True)
    if job.ds.entry.history is not None:
        from health_data_registry.derived_marts import materialize

        said.append(f"marts written: {', '.join(materialize(job.lake, job.registry, job.ds.id)) or 'none'}")
    return Run(True, said)


def _without_addresses(text: str) -> str:
    """``text`` with every address left out: a lookup's holds ids from private stores, and this repo's run logs are
    public."""
    return re.sub(r"https?://\S+", "OpenAlex", text)


def _lookup(job: Job, crawl: checkpoint.Crawl) -> Run:
    from health_data_registry import openalex_harvest
    from health_data_registry.access import CrawlStopped
    from health_data_registry.adapters.openalex import OpenAlexLayoutError
    from health_data_registry.fetch import FetchRefused

    job.telemetry = job.telemetry or openalex_harvest.Telemetry()
    polite = job.get if job.get is not None else openalex_harvest.getter(job.registry, job.lake, job.ds)
    account = job.get or openalex_harvest.account_getter(job.registry, job.lake, job.ds)
    try:
        summary = openalex_harvest.harvest(
            job.registry,
            job.lake,
            job.ds,
            # Each answer is saved with the checkpoint, so a run that was stopped stores it without asking again.
            send=polite,
            wrap=crawl.wrap,
            saved=[unit["url"] for unit in crawl.units.values()],
            flush_every=job.cfg.flush_every_units,
            telemetry=job.telemetry,
            account=account,
        )
    except openalex_harvest.HarvestRefused as e:
        raise IngestRefused(str(e)) from e
    except (OpenAlexLayoutError, FetchRefused) as e:
        return Run(False, [], failed=_without_addresses(getattr(e, "message", str(e))))
    except (checkpoint.TimeUp, CrawlStopped):
        raise
    except Exception as e:
        # A traceback could name what was asked, so only the kind of error is said.
        raise IngestRefused(f"stopped on an unexpected {type(e).__name__}") from None
    said = summary.lines()
    if summary.stopped:
        # Every saved answer is in the store, but for the pages of a walk not read to its end: those are still to
        # be read, so the next run starts from the store and them alone.
        if not summary.unstored:
            crawl.keep_only(summary.unfinished) if summary.unfinished else crawl.complete()
        return Run(False, [*said[:-1], _partial(f"{job.ds.id}: {said[-1]}")], paused=True)
    return Run(True, said)


READERS: Final[dict[str, Reader]] = {
    "harvest": _harvest,
    "lookup": _lookup,
    "listing": _listing,
    "fill": _fill,
    "dashboard": _fill,
}


def crawl_of(
    job: Job,
    stores: Sequence[Dataset],
    flush: Callable[[], None],
) -> checkpoint.Crawl:
    ds = job.ds
    return checkpoint.Crawl(
        lake=job.lake,
        source=ds.id,
        scope=job.years or "latest",
        config=checkpoint.fingerprint([m.entry.model_dump(mode="json") for m in stores]),
        raw=private.area(job.lake, ds.id) / private.RAW_DIR,
        keep=lambda fetched: private.write_raw_private(job.lake, ds, [fetched]),
        flush=flush,
        every_units=job.cfg.flush_every_units,
        every_s=job.cfg.flush_every_s,
        time_limit_s=job.cfg.time_limit_s,
    )


def _check_lookup(job: Job) -> None:
    """A lookup needs its key. Checked before anything is asked."""
    key = capabilities(job.ds.entry).bearer
    if kind_of(job.ds) != "lookup" or key is None or job.get is not None:
        return
    if not os.environ.get(key[1], "").strip():
        raise IngestRefused(f"no {key[1]}, so nothing was asked")


def _reads(job: Job) -> list[str]:
    """The other sources' stores a run reads: a lookup's seeds."""
    if kind_of(job.ds) != "lookup":
        return []
    from health_data_registry import openalex_harvest

    return openalex_harvest.seed_stores(job.registry, job.ds)


def _flusher(held: Storage | None) -> Callable[[], None]:
    """What sends a run's work home as it goes."""

    def flush() -> None:
        if held is not None:
            held.save()

    return flush


def ingest(job: Job, *, api: Any = None, sleep: Callable[[float], None] = time.sleep) -> int:
    """Run one source's crawl, keeping it in private storage when `api` is given; 0 when it finished, or a lookup's
    allowance is used up and it leaves the rest to the next run."""
    host = HostState.of(job.lake, job.ds, api)
    if job.ds.entry.tier == "live":
        from health_data_registry import kept_live
        from health_data_registry.crawl import fetcher, shared_robots

        # No fetch log: with one, a file type streams the publisher's file to lake/raw/, and no raw response of a
        # live source is saved. The pace is the access policy's, as on the server.
        keeper = _keeper(job)
        more = {} if keeper is None else {"pictures": keeper}
        get = job.get or fetcher(job.registry, None, robots=shared_robots(job.registry), **more)
        host.restore()
        if (said := _refused_already(job)) is not None:
            return _said_and_failed(said)
        try:
            with _minding(host, job.ds):
                return kept_live.run(
                    job.lake,
                    job.ds,
                    get,
                    pages=keeper,
                    api=api,
                    scheduled=job.scheduled,
                    max_age_days=job.cfg.live_copy_max_age_days,
                    retry_waits_s=job.cfg.retry_waits_s,
                    sleep=sleep,
                )
        finally:
            host.save()
    kind = kind_of(job.ds)
    if kind is None:
        raise IngestRefused(f"{job.ds.id} is loaded by refresh, not by ingest")
    stores = members(job.registry, job.ds)
    if stores[0].id != job.ds.id:
        raise IngestRefused(f"{job.ds.id} is filled by the run of {stores[0].id}")
    private.require_private(job.ds)
    held = None if api is None else storage(api, job.lake, job.ds, stores, job.cfg)
    _check_lookup(job)
    if held is not None:
        held.reads = _reads(job)
        held.restore()
    if (ended := _ended_before_asking(job, held, host)) is not None:
        return ended

    crawl = crawl_of(job, stores, _flusher(held))
    try:
        with _minding(host, job.ds):
            run = _attempts(job, READERS[kind], crawl, sleep)
    finally:
        try:
            _keep_both(host, held)
            _pages(job, held, host)
        finally:
            _say_telemetry(job)  # after what was read is sent home
    if crawl.blocked:
        _refusal_said()
    if run.done or run.paused:
        return 0
    return _unfinished(job, crawl, run)


def _say_telemetry(job: Job) -> None:
    """A lookup run's counts, however it ended. A count that can't be worked out or written never fails the run."""
    if job.telemetry is None:
        return
    lines = [f"::warning::{job.ds.id}: this run's counts couldn't be worked out"]
    with contextlib.suppress(Exception):
        lines = job.telemetry.lines(job.lake, job.ds.id)
    with contextlib.suppress(Exception):
        _say(lines)


def _keep_both(host: HostState, held: Storage | None) -> None:
    """Send the host record first (it is small, and it is what stops the next job), then what was read. What was read
    is kept even when the record can't be sent; the run then fails with why."""
    try:
        host.save()
    finally:
        if held is not None:
            held.save()


def _unfinished(job: Job, crawl: checkpoint.Crawl, run: Run) -> int:
    if run.asked_all:
        return _said_and_failed(
            f"FAIL {job.ds.id}: {run.failed}. The others are stored; the next run asks for every page again"
        )
    error = next(iter(crawl.errors.values()), None)
    if error and capabilities(job.ds.entry).looks_up_stores:
        error = _without_addresses(error)
    saved = f"{len(crawl.units)} responses"
    # A fill's files are held in their own index, not as the crawl's units.
    if files := len(_read_json(job.lake / "crawl_state" / "files" / f"{job.ds.id}.json").get("files", {})):
        saved += f" and {files} files"
    said = f"FAIL {job.ds.id}: {run.failed}. {saved} saved; the next run goes on from there"
    return _said_and_failed(said + (f" (last error: {error})" if error else ""))


def _pages(job: Job, held: Storage | None, host: HostState) -> None:
    """The page pictures, after the rows are stored, in a commit of their own. A refusal of the notes tab is
    recorded for the host as any other is. No picture step fails the run; a refusal record that can't be sent does."""
    if job.pages is None:
        return
    keeper, get = job.pages
    with _minding(host, job.ds):  # a host already stopped is refused by the getter itself
        _say(keeper.finish(get))
    _say_if_stopped(job.ds.entry.source.host, job.lake)
    if held is not None:
        try:
            held.save_pages()
        except Exception as e:  # noqa: BLE001 - the rows are stored; a picture upload never fails the run
            _say([f"::warning::{job.ds.id}: the page pictures weren't uploaded ({type(e).__name__})"])
    host.save()  # a refusal of the notes tab stops the next job too; the rows are already stored


def _attempts(job: Job, read: Reader, crawl: checkpoint.Crawl, sleep: Callable[[float], None]) -> Run:
    """Read until the crawl finishes, trying again after each configured wait while a publisher error is why it
    didn't. A spent time limit, a held host or a refusal of this client ends the run at once."""
    from health_data_registry.access import CrawlStopped

    waits = list(job.cfg.retry_waits_s)
    while True:
        try:
            run = read(job, crawl)
        except checkpoint.TimeUp as e:
            return Run(False, [], failed=str(e))
        except CrawlStopped as e:  # another crawler holds the host
            run = Run(False, [], failed=str(e))
        _say(run.said)
        if run.paused:
            return run
        if run.done or run.asked_all:
            crawl.complete()
            return run
        if run.spent or not waits or not crawl.errors or crawl.blocked:
            return run
        print(f"{job.ds.id}: {run.failed}; trying again in {waits[0]:.0f} s")
        sleep(waits.pop(0))


def _say(lines: Sequence[str]) -> None:
    for line in lines:
        print(line)
    _summary(lines)


def _summary(lines: Sequence[str]) -> None:
    """The run's lines on the workflow's job summary, so a run that stored nothing says so there. A notice's
    workflow command is for the log alone."""
    if (path := os.environ.get("GITHUB_STEP_SUMMARY")) and lines:
        with Path(path).open("a", encoding="utf-8") as fh:
            fh.write("\n".join(re.sub(r"^::notice title=[^:]*::", "", x) for x in lines) + "\n")


def fetch_host_state(api: Any, to: Path) -> int:
    """Copy the recorded refusals to `to`, for a job that reads publishers and isn't an ingest: with
    ``HDR_HOST_STOPS`` naming that folder, its fetchers leave a stopped host alone."""
    repo = naming.assert_private(api, naming.ops_dataset(HOST_STATE, naming.private_owner()))
    api.snapshot_download(repo, repo_type="dataset", local_dir=to, allow_patterns=["hosts/*/stops/*"])
    stopped = [p for p in (to / "hosts").glob("*") if stopped_until(p.name, root=to) is not None]
    print(f"{len(stopped)} hosts are left alone after a refusal")
    return 0


def client() -> Any:
    from huggingface_hub import HfApi

    token = os.environ.get("HF_TOKEN", "").strip()
    if not token:
        raise IngestRefused(
            "no HF_CRAWL_TOKEN or HF_TOKEN, so nothing read could be kept and nothing was read. Add the "
            "HF_CRAWL_TOKEN repository secret (read and write on the private datasets, docs/dev/naming.md)"
        )
    return HfApi(token=token)


def command(registry: Registry, lake: Path, source_id: str, *, years: str | None, scheduled: bool,
            store: bool, max_requests: int | None = None, unread: bool = False) -> int:  # fmt: skip
    """`health-data-registry ingest`."""
    from health_data_registry.registry import UnknownDataset

    config = ingestion(registry.root)
    try:
        if config is None:
            raise IngestRefused("control_plane/ingestion.yaml is missing")
        if max_requests is not None and max_requests < 1:
            raise IngestRefused(f"--max-requests is 1 or more, not {max_requests}")
        job = Job(registry, lake, dataset(registry, source_id), config.crawl, years=years or None,
                  scheduled=scheduled, max_requests=max_requests, unread=unread)  # fmt: skip
        return ingest(job, api=client() if store else None)
    except (IngestRefused, private.PrivateRefused, naming.NotPrivate, naming.BadName, UnknownDataset) as e:
        print(f"FAIL {source_id}: {e}", file=sys.stderr)
        return 1
