"""The ingest job (ADR 0029): every source that isn't a whole-file refresh, run by one command from the catalog.

    health-data-registry ingest-jobs <kind> [--scheduled]     the catalog's sources of one kind, for a job matrix
    health-data-registry ingest <source> [--years Y] [--scheduled] [--no-store]

A source's kind is read from its catalog entry, so a new source of an existing kind needs no code and no workflow:

    harvest    DOI-published conference abstracts (type doi) and PubMed records (type eutils)
    listing    a paged listing of item pages, into a private store
    fill       a private store of records, read a partition at a time
    dashboard  a dashboard the publisher overwrites (`history`)

`ingest-jobs keep` lists the sources read live, and `ingest` on one saves its intermediate and mart tables
(kept_live.py), never a raw response, so it uses neither the checkpoint nor the crawl state.

A run restores the source's private stores and its crawl state from private Hugging Face datasets, reads, and sends
back what it saved, during the run as well as at the end. A publisher error leaves the crawl unfinished: it is tried
again in the same run after the configured waits, and again by the next run, from where it stopped
(checkpoint.py). It reads HF_TOKEN.
"""

from __future__ import annotations

import os
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from health_data_registry import checkpoint, naming, private
from health_data_registry.adapters import capabilities
from health_data_registry.landing import Crawling, ingestion
from health_data_registry.registry import Dataset, Registry

KINDS: Final = ("harvest", "listing", "fill", "dashboard")
ALL: Final = "all"
KEEP: Final = "keep"  # the sources read live, whose intermediate and mart tables are saved (kept_live.py)
STORE_FILES: Final = ["*.jsonl", "*.manifest.json"]
# The page pictures beside them (page_pictures.py; its UPLOADED and RESTORED, which a test holds equal).
PAGE_UPLOADS: Final = "pages/*"
PAGE_RECORDS: Final = "pages/*.page.json"
# What of a lake is the crawl's state: its checkpoints and the fetch log that keeps the pace. The saved bytes are
# each store's raw folder (Storage._raw).
STATE_FILES: Final = ["private/_crawl/**", "fetch_log/**", "crawl_state/**"]


class IngestRefused(ValueError):
    """The run can't start. The message is for the maintainer."""


def kind_of(ds: Dataset) -> str | None:
    entry = ds.entry
    if capabilities(entry).runner == "harvest":
        return "harvest"
    if entry.history is not None:
        return "dashboard"
    if entry.private_store == "records":
        return "fill"
    if entry.private_store == "rows" and getattr(entry.source.config(), "shape", None) == "listing":
        return "listing"
    return None


def members(registry: Registry, ds: Dataset) -> list[Dataset]:
    """The sources one run writes: a listing's stores are filled together, by the first of them."""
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


@dataclass
class Storage:
    """One source's private datasets: its stores (one per member) and its crawl state."""

    api: Any
    lake: Path
    stores: list[str]  # member source ids
    state: str  # the dataset that holds the crawl state

    def _repo(self, repo_id: str) -> str:
        return naming.assert_private(self.api, repo_id)  # before every read and write

    def _store_repo(self, source_id: str) -> str:
        return self._repo(naming.private_dataset(source_id, naming.private_owner()))

    def _raw(self) -> list[str]:
        return [f"private/{s}/{private.RAW_DIR}/*" for s in self.stores]

    def restore(self) -> None:
        """The crawl state with the saved bytes its checkpoints name, so a restart asks for nothing twice."""
        self.api.snapshot_download(
            self._repo(self.state),
            repo_type="dataset",
            local_dir=self.lake,
            allow_patterns=[*STATE_FILES, *self._raw()],
        )
        for source_id in self.stores:
            self.api.snapshot_download(
                self._store_repo(source_id),
                repo_type="dataset",
                local_dir=private.area(self.lake, source_id),
                allow_patterns=[*STORE_FILES, PAGE_RECORDS],
            )

    def _upload(self, repo: str, folder: Path, allow: list[str], ignore: list[str]) -> None:
        self.api.upload_folder(
            repo_id=repo,
            repo_type="dataset",
            folder_path=folder,
            allow_patterns=allow,
            ignore_patterns=ignore,
            commit_message="ingest",
        )

    def save(self) -> None:
        """The stores, then the saved bytes, then the checkpoints: a checkpoint never names bytes not yet sent."""
        for source_id in self.stores:
            folder = private.area(self.lake, source_id)
            if folder.is_dir():
                self._upload(self._store_repo(source_id), folder, STORE_FILES, ["raw/*", "*.tmp"])
        self._upload(self._repo(self.state), self.lake, self._raw(), ["*.tmp"])
        self._upload(self._repo(self.state), self.lake, STATE_FILES, ["*.tmp"])

    def save_pages(self) -> None:
        """The page pictures and their records, each store's own."""
        for source_id in self.stores:
            folder = private.area(self.lake, source_id)
            if any(folder.glob(PAGE_UPLOADS)):
                self._upload(self._store_repo(source_id), folder, [PAGE_UPLOADS], ["*.tmp"])


def storage(api: Any, lake: Path, ds: Dataset, stores: Sequence[Dataset], cfg: Crawling) -> Storage:
    job = cfg.state_datasets.get(ds.id) or f"ingest-{naming.source_slug(ds.id)}"
    return Storage(api, lake, [m.id for m in stores], naming.ops_dataset(job, naming.private_owner()))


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


Reader = Callable[["Job", checkpoint.Crawl], Run]


@dataclass
class Job:
    registry: Registry
    lake: Path
    ds: Dataset
    cfg: Crawling
    years: str | None = None
    scheduled: bool = False
    max_requests: int | None = None  # one listing slice; None: the config's
    get: Any = None  # tests pass a fake; else the polite getter
    requests_sent: int = 0  # by every attempt so far; the limit holds for the whole job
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
    from health_data_registry.adapters.eutils import EutilsBusy, EutilsLayoutError
    from health_data_registry.fetch import FetchRefused

    get = crawl.wrap(
        job.get if job.get is not None else eutils_harvest.getter(job.registry, job.lake, job.ds)
    )
    try:
        asked = eutils_harvest.years(job.ds, job.years)
    except eutils_harvest.HarvestRefused as e:
        raise IngestRefused(str(e)) from e
    refused = (eutils_harvest.HarvestRefused, EutilsLayoutError, FetchRefused)
    if not asked:
        first = eutils_harvest.config(job.ds).first_year
        return Run(True, [f"{job.ds.id}: nothing to read for {job.years}; this source starts in {first}"])

    def keeping(ask: Callable[[], Any]) -> Any:
        """A saved answer that can't be read would be replayed, and fail every later run the same way, so all are
        forgotten. A busy answer is already dropped and a failed request saved nothing: the rest are kept."""
        try:
            return ask()
        except EutilsBusy:
            raise
        except EutilsLayoutError:
            crawl.forget()
            raise

    def read(year: int | None) -> Any:
        return keeping(
            lambda: eutils_harvest.harvest(job.registry, job.lake, job.ds, int(year or 0), get=get)
        )

    try:
        run = _by_year(asked, read, refused)
        if (
            run.done and job.years is None
        ):  # the weekly run reads recent years: fetch retractions elsewhere too
            run.said += keeping(
                lambda: eutils_harvest.sweep_retractions(job.registry, job.lake, job.ds, get=get)
            )
    except refused as e:
        run = Run(False, [], failed=getattr(e, "message", str(e)))
    return run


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

    dashboard = job.ds.entry.history is not None
    # A dashboard's read is one dated reading of the screen: a saved one is never read again as a later day's.
    keeper = _keeper(job)
    polite = _polite(job, keeper)
    get = crawl.wrap(polite, replay=not dashboard and private.keeps_raw(job.ds))
    summary = fill(job.lake, job.ds, get, if_due=dashboard and job.scheduled)
    if summary.not_due is not None:
        return Run(True, [f"last read {summary.not_due}, so no read is due yet; nothing was fetched"])
    said = [f"{len(summary.written)} partitions stored, {summary.rows} records"]
    said += [f"::warning::{job.ds.id}: {w}" for w in summary.warnings]
    if keeper is not None:  # the pictures wait until the rows are stored (_pages)
        job.pages = (keeper, polite if summary.failed is None else None)
    if summary.failed is not None:
        return Run(False, said, failed=f"stopped at partition {summary.failed}: {summary.reason}")
    if summary.unread:
        said += [
            f"::warning::{job.ds.id}: {name} couldn't be read: {why}" for name, why in summary.unread.items()
        ]
        failed = f"{len(summary.unread)} partitions couldn't be read ({', '.join(summary.unread)})"
        return Run(False, said, failed=failed, asked_all=True)
    if summary.stale is not None:  # no marts either: they run the same models
        return Run(False, said, failed=summary.stale, asked_all=True)
    if dashboard:
        from health_data_registry.derived_marts import materialize

        said.append(f"marts written: {', '.join(materialize(job.lake, job.registry, job.ds.id)) or 'none'}")
    return Run(True, said)


READERS: Final[dict[str, Reader]] = {
    "harvest": _harvest,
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


def ingest(job: Job, *, api: Any = None, sleep: Callable[[float], None] = time.sleep) -> int:
    """Run one source's crawl, keeping it in private storage when `api` is given; 0 when it finished."""
    if job.ds.entry.tier == "live":
        from health_data_registry import kept_live
        from health_data_registry.crawl import fetcher, shared_robots

        # No fetch log: with one, a file type streams the publisher's file to lake/raw/, and no raw response of a
        # live source is saved. The pace is the access policy's, as on the server.
        keeper = _keeper(job)
        more = {} if keeper is None else {"pictures": keeper}
        get = job.get or fetcher(job.registry, None, robots=shared_robots(job.registry), **more)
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
    kind = kind_of(job.ds)
    if kind is None:
        raise IngestRefused(f"{job.ds.id} is loaded by refresh, not by ingest")
    stores = members(job.registry, job.ds)
    if stores[0].id != job.ds.id:
        raise IngestRefused(f"{job.ds.id} is filled by the run of {stores[0].id}")
    private.require_private(job.ds)
    held = None if api is None else storage(api, job.lake, job.ds, stores, job.cfg)
    if held is not None:
        held.restore()
    crawl = crawl_of(job, stores, (lambda: None) if held is None else held.save)
    try:
        run = _attempts(job, READERS[kind], crawl, sleep)
    finally:
        if held is not None:
            held.save()
        _pages(job, held)
    if run.done:
        return 0
    if run.asked_all:
        said = (
            f"FAIL {job.ds.id}: {run.failed}. The others are stored; the next run asks for every page again"
        )
        print(said, file=sys.stderr)
        _summary([said])
        return 1
    error = next(iter(crawl.errors.values()), None)
    said = (
        f"FAIL {job.ds.id}: {run.failed}. {len(crawl.units)} responses saved; the next run goes on from there"
    )
    said += f" (last error: {error})" if error else ""
    print(said, file=sys.stderr)
    _summary([said])
    return 1


def _pages(job: Job, held: Storage | None) -> None:
    """The page pictures, after the rows are stored, in a commit of their own. Nothing here fails the run."""
    if job.pages is None:
        return
    keeper, get = job.pages
    _say(keeper.finish(get))
    if held is not None:
        try:
            held.save_pages()
        except Exception as e:  # noqa: BLE001 - the rows are stored; a picture upload never fails the run
            _say([f"::warning::{job.ds.id}: the page pictures weren't uploaded ({type(e).__name__})"])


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
    """The run's lines on the workflow's job summary, so a run that stored nothing says so there."""
    if (path := os.environ.get("GITHUB_STEP_SUMMARY")) and lines:
        with Path(path).open("a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")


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
            store: bool, max_requests: int | None = None) -> int:  # fmt: skip
    """`health-data-registry ingest`."""
    from health_data_registry.registry import UnknownDataset

    config = ingestion(registry.root)
    try:
        if config is None:
            raise IngestRefused("control_plane/ingestion.yaml is missing")
        if max_requests is not None and max_requests < 1:
            raise IngestRefused(f"--max-requests is 1 or more, not {max_requests}")
        job = Job(registry, lake, dataset(registry, source_id), config.crawl, years=years or None,
                  scheduled=scheduled, max_requests=max_requests)  # fmt: skip
        return ingest(job, api=client() if store else None)
    except (IngestRefused, private.PrivateRefused, naming.NotPrivate, naming.BadName, UnknownDataset) as e:
        print(f"FAIL {source_id}: {e}", file=sys.stderr)
        return 1
