"""The batch fill of a private-store source whose models run in memory (CatalogEntry.models_in_memory).

The maintainer's decision of 11 Dec 2026 (#549) keeps MDHHS's STI tables in their own private store, never in the
public lake, a public release or git. This module reads the source's declared pages and stores them a partition at a
time, the "streaming batch": each partition is written as soon as its pages are read, so a run that stops (the
publisher fails, the job's time runs out) keeps every partition it finished, and the next run reads them again.

- **Partitions.** A source whose html_table pages declare a place set (``PageParameters.places``) gets one partition
  per place, named from that place's parameter values (``s-0``, ``c-82``), holding that place's pages. Any other
  source is one partition, ``all``.
- **Pace.** One crawler per host for this user (``access.HostLock``), and every request at the source's pace, at
  least crawl.MIN_INTERVAL_S, with the time of each request written to the lake before it is sent
  (``access.PaceStore``), so a restart can't send two requests closer than the pace. The getter under it is the
  polite getter every read uses (robots.txt, the same pace in memory, a block stops the run).
- **What is stored.** The publisher's records as read (private.write_records): never a computed value, never a field
  the contract doesn't read. The models run over them in memory on each question, as for a live read.

Never on a clinician's question: the fill is the maintainer's command (``fill-private``) and its workflow.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from health_data_registry import history
from health_data_registry.access import HostLock, PaceState, PaceStore
from health_data_registry.registry import Dataset
from health_data_registry.store import RawFetch

ALL = "all"  # the one partition of a source without a place set
_UNSAFE = re.compile(r"[^a-z0-9_.=-]+")


@dataclass(frozen=True)
class Part:
    """One partition: its name, the pages it holds (a Read.scope, None for every page) and the place it is."""

    name: str
    scope: dict[str, frozenset[str]] | None
    place: str | None = None


def parts(ds: Dataset) -> list[Part]:
    """The source's partitions, in the catalog's order. Two places whose names would collide are refused."""
    from health_data_registry.source_config import HtmlTableConfig

    cfg = ds.entry.source.config()
    pset = cfg.pages.place_set() if isinstance(cfg, HtmlTableConfig) and cfg.pages is not None else None
    if pset is None or pset.places is None:
        return [Part(ALL, None)]
    out: list[Part] = []
    seen: dict[str, str] = {}
    for row, place in zip(pset.values, pset.places, strict=True):
        name = _UNSAFE.sub("_", "-".join(v.lower() for v in row)).strip("-_.=")[:64] or "_"
        if not name[0].isalnum():
            name = f"p{name}"[:64]
        if name in seen:
            raise ValueError(
                f"{ds.id}: the places {seen[name]!r} and {place!r} would share partition {name!r}"
            )
        seen[name] = place
        out.append(Part(name, {f: frozenset({v}) for f, v in zip(pset.fields, row, strict=True)}, place))
    return out


def missing_places(ds: Dataset, stored: Iterable[str]) -> list[str]:
    """The declared places whose partition the store doesn't hold, in the catalog's order."""
    have = set(stored)
    return [p.place or p.name for p in parts(ds) if p.name not in have]


class PersistedPace:
    """Each request at least ``seconds`` after the last one to its host, by the time saved in the lake before the
    request is sent, so a fill that restarts keeps the pace. Wraps the polite getter, which paces in memory too."""

    def __init__(
        self,
        get: Callable[..., RawFetch],
        lake: Path,
        seconds: float,
        *,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.get, self.seconds, self.clock, self.sleep = get, seconds, clock, sleep
        self.store = PaceStore(lake, clock=clock)

    def __call__(self, url: str, *args: Any, **kwargs: Any) -> RawFetch:
        host = (urlsplit(url).hostname or "").lower()
        if not host:
            raise ValueError(f"{url!r} names no host")
        saved = getattr(self.get, "has", None)  # a response a crawl already saved asks the publisher nothing
        if callable(saved) and saved(url, *args, **kwargs):
            return self.get(url, *args, **kwargs)
        state = self.store.load(host)
        if state.last_request_at is not None:
            while (left := state.last_request_at + self.seconds - self.clock()) > 0:
                self.sleep(left)
        self.store.save(
            PaceState(host=host, last_request_at=self.clock(), pace_s=self.seconds)
        )  # before sending
        return self.get(url, *args, **kwargs)

    def for_source(self, source: Any) -> PersistedPace | Callable[..., RawFetch]:
        """The getter bound to one source (adapters.scoped), still paced: the bound getter is wrapped too."""
        bind = getattr(self.get, "for_source", None)
        if not callable(bind):
            return self
        return PersistedPace(bind(source), self.store.root, self.seconds, clock=self.clock, sleep=self.sleep)

    def __getattr__(self, name: str) -> Any:  # the polite getter's other attributes (its log, its policy)
        return getattr(self.get, name)


@dataclass
class FillSummary:
    source: str
    written: list[str] = field(default_factory=list)  # partitions stored by this run, in order
    rows: int = 0
    failed: str | None = None  # the partition that stopped the run, if one did
    pending: list[str] = field(
        default_factory=list
    )  # partitions left for the next run: its files were used up
    unread: dict[str, str] = field(default_factory=dict)  # partitions whose page isn't as described, and why
    not_due: str | None = None  # a source with `history` last read too recently: that date; nothing was read
    reason: str | None = None
    # Why partitions were stored without their checks: this install's compiled models don't fit its contracts.
    stale: str | None = None
    warnings: list[str] = field(
        default_factory=list
    )  # data checks the read itself failed (reported, still stored), and places flagged person-level


def fill(
    lake: Path,
    ds: Dataset,
    get: Callable[..., RawFetch],
    *,
    only: Iterable[str] | None = None,
    hold_host: bool = True,
    if_due: bool = False,
    clock: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
) -> FillSummary:
    """Read and store the source's partitions in order (only those named in `only`, when given). A partition whose
    page isn't laid out as the catalog describes is named in the summary with why, keeps the copy stored before, and
    the next one is read (ADR 0029). Any other failure (a publisher that doesn't answer, a refusal, a check that
    didn't run) stops there: the ones before it stay stored, and the summary names it and why.

    A source with `history` is read whole as one dated read (private.write_history); with `if_due`, only when its
    declared days have passed since the newest read in the lake's private store."""
    from health_data_registry import private
    from health_data_registry.crawl import MIN_INTERVAL_S

    private.require_private(ds)
    if not ds.entry.models_in_memory:
        raise private.PrivateRefused(
            "not_modelled", f"{ds.id} has no models that run in memory, so it isn't filled page by page"
        )
    if if_due and (checked_at := _not_due(lake, ds, clock())) is not None:
        return FillSummary(ds.id, not_due=checked_at)
    wanted = set(only) if only is not None else None
    todo = [p for p in parts(ds) if wanted is None or p.name in wanted]
    if wanted is not None and (unknown := sorted(wanted - {p.name for p in todo})):
        raise ValueError(f"{ds.id} has no partition {', '.join(unknown)}")
    source = ds.entry.source
    seconds = max(MIN_INTERVAL_S, source.min_interval_s or 0.0, source.fetching.file_gap_s)
    paced = PersistedPace(get, lake, seconds, clock=clock, sleep=sleep)
    fields = sorted({c.source_field for c in ds.contract.columns})
    summary = FillSummary(ds.id)
    with HostLock(ds.entry.source.host) if hold_host else _Nothing():
        for part in todo:
            if not _fill_part(lake, ds, paced, fields, part, summary):
                break
    return summary


def _fill_part(
    lake: Path, ds: Dataset, get: Any, fields: list[str], part: Part, summary: FillSummary
) -> bool:
    """Read, check and store one partition, and say in the summary how it went; False when the run stops at it."""
    from health_data_registry.adapters.errors import LayoutError
    from health_data_registry.checkpoint import BatchFull
    from health_data_registry.fetch import FetchRefused
    from health_data_registry.staging import ContractLayoutRefused

    try:
        unread: list[str] = []
        records, fetches, person_level = _read_part(_holding(lake, ds), get, fields, part, unread)
        why = _judged(ds, records, fetches, person_level, summary)
    except BatchFull:  # the stored copy stays; a later part may still be read from files already saved
        summary.pending.append(part.name)
        return True
    except (LayoutError, ContractLayoutRefused) as e:  # this place's page only
        # A file's error can quote what its cells hold, and this job's log is public.
        said = "the files aren't laid out as the catalog describes" if _of_files(ds) else str(e)
        summary.unread[part.name] = said or type(e).__name__
        return True
    # A publisher or network failure, or a refusal by the access policy: the parts already stored stay, and the
    # summary says where it stopped.
    except (FetchRefused, OSError, ValueError, RuntimeError) as e:
        why = str(e) or type(e).__name__
    if why is not None:  # the stored copy of this place stays as it was
        summary.failed, summary.reason = part.name, why
        return False
    if unread and _of_files(ds):  # names and reasons stay in the private copy's manifest: this log is public
        summary.warnings.append(
            f"{len(unread)} linked file(s) couldn't be read as declared or were held back by the person-level "
            "row check; the others were read."
        )
    _keep(lake, ds, part.name, records, fetches, person_level, summary, unread)
    return True


def _stored(lake: Path, ds: Dataset) -> tuple[list[history.Read], set[str]]:
    """A dated source's stored reads, and every address their pages were fetched from."""
    from health_data_registry import private

    reads, manifests, _ = private.history_reads(private.area(lake, ds.id), ds)
    return reads, {str(page["url"]) for m in manifests for page in m.get("pages") or []}


def _holding(lake: Path, ds: Dataset) -> Dataset:
    """``ds`` told which dashboard pages the stored reads already fetched, so a past value isn't read twice."""
    spec = ds.entry.source.tableau
    if ds.entry.history is None or spec is None or not any(v.each_past for v in spec.views):
        return ds
    _reads, fetched = _stored(lake, ds)
    return history.holding(ds, fetched)


def _judged(
    ds: Dataset,
    records: list[dict[str, Any]],
    fetches: list[RawFetch],
    person_level: str,
    summary: FillSummary,
) -> str | None:
    """Why the partition's checks keep the stored copy, or None. A flagged partition is stored nowhere it could be
    served from (_keep), so its rows aren't checked."""
    if person_level:
        return None
    from health_data_registry.live import LiveModelsUnavailable

    try:
        return checked(ds, records, fetches, summary.warnings)
    except LiveModelsUnavailable as e:
        # A fault of this install, not of what was read: the read is kept (hard rule 15), and every answer from the
        # store runs the checks on it again. The job says so and fails.
        if summary.stale is None:
            summary.stale = f"{e}; what was read is stored, without its data checks"
            summary.warnings.append(summary.stale)
        return None


def _keep(
    lake: Path,
    ds: Dataset,
    partition: str,
    records: list[dict[str, Any]],
    fetches: list[RawFetch],
    person_level: str,
    summary: FillSummary,
    unread: list[str],
) -> None:
    """Store one partition that passed its checks, and count it in the summary. One flagged person-level is kept
    and flagged, and not built into the rows the source is served from."""
    from health_data_registry import private

    if person_level:
        _flag(lake, ds, partition, person_level, fetches, summary)
        return
    if ds.entry.history is None:
        summary.rows += private.write_records(lake, ds, partition, records, fetches)
    elif stored := private.write_history(lake, ds, records, fetches, unread=unread):
        summary.rows += stored
    else:
        return  # unchanged since the newest stored read: recorded as checked, no new copy
    summary.written.append(partition)


def _not_due(lake: Path, ds: Dataset, now: float) -> str | None:
    """The date of the newest stored read of a source with `history`, when its next read isn't due yet."""
    from health_data_registry import private

    if (rule := ds.entry.history) is None:
        return None
    reads, _, _ = private.history_reads(private.area(lake, ds.id), ds)
    checked_at = history.last_checked(reads)
    return None if history.is_due(rule, checked_at, datetime.fromtimestamp(now, UTC).date()) else checked_at


def _read_part(
    ds: Dataset, get: Any, fields: list[str], part: Any, unread: list[str]
) -> tuple[list[dict[str, Any]], list[RawFetch], str]:
    """One partition's records as read, the pages they came from, and why the row guard reads them as one row per
    person ("" when it doesn't). Each file or record a page couldn't read is added to `unread`, with why.

    A linked file is a page of its own, so one the row guard flags is held back alone: its rows are left out and it
    is listed in `unread`. Only when no other linked file is left is the whole partition flagged."""
    from health_data_registry.adapters import pages

    records: list[dict[str, Any]] = []
    fetches: list[RawFetch] = []
    person_level = ""
    held: list[str] = []
    for page in pages(ds.entry, get, fields=fields, scope=part.scope):
        fetches.append(page.fetch)
        person_level = person_level or page.person_level
        unread += [r["reason"] for r in page.rejected]
        if page.person_level and page.records and _of_files(ds):
            held.append(f"{_file_name(ds, page.records[0])}: held back by the person-level row check")
            continue
        records += [dict(r) for r in page.records]  # as read: write_records refuses anything else
    if held and records:
        unread += held
        person_level = ""
    if ds.entry.history is not None:  # a dashboard's typed values, as text, exactly as a live read keeps them
        records = [{k: None if v is None else str(v) for k, v in r.items()} for r in records]
    return records, fetches, person_level


def _file_name(ds: Dataset, record: Mapping[str, Any]) -> str:
    """The link text of the file a record was read from."""
    from health_data_registry.source_config import HttpsFileConfig

    cfg = ds.entry.source.config()
    linked = cfg.linked if isinstance(cfg, HttpsFileConfig) else None
    return "" if linked is None else str(record[linked.field])


def _of_files(ds: Dataset) -> bool:
    """Whether the source reads files a page links, whose words this job's public log never carries."""
    from health_data_registry.history import of_report_files

    return ds.entry.history is not None and of_report_files(ds.entry)


def _flag(
    lake: Path, ds: Dataset, partition: str, reason: str, fetches: list[RawFetch], summary: FillSummary
) -> None:
    """A place that reads as one row per person: its responses are saved (never a dashboard's, keeps_raw) and the
    flag recorded; its rows are not stored, so what was stored of it before stays."""
    from health_data_registry import private
    from health_data_registry.landing import flag_person_level

    if private.keeps_raw(ds):
        private.write_raw_private(lake, ds, fetches)
    flag_person_level(lake, ds.id, partition, reason, [f.sha256 for f in fetches])
    why = "the person-level row check" if _of_files(ds) else reason.rstrip(".")
    summary.warnings.append(
        f"{partition}: reads as one row per person ({why}). It was saved and flagged, and nothing "
        "was deleted; its rows aren't stored or served until masking on read is built."
    )


def checked(
    ds: Dataset, records: list[dict[str, Any]], fetches: list[RawFetch], failed: list[str] | None = None
) -> str | None:
    """Run the source's models over one partition's records in memory, as an answer would, before they replace the
    stored copy: why they can't be stored (a check that didn't run), or None. A layout the staging refuses raises its
    own refusal. Nothing is kept: the connection is in memory and closed.

    For a source with `history` the checks see this read alone, before answers add the earlier reads to it, and
    what failed is added to `failed`: a shrunken dashboard is stored and said, not hidden by the earlier rows."""
    import duckdb

    from health_data_registry.live import LiveProvenance, load_live
    from health_data_registry.quality import expected_ids, unchecked_message

    if ds.entry.history is not None:
        today = max(f.retrieved_at for f in fetches).astimezone(UTC).date().isoformat()
        records = history.serve(ds.entry.history, [history.Read(today, records)]).rows
    con = duckdb.connect(":memory:")
    try:
        staged = load_live(
            con, ds, records, provenance=LiveProvenance("fill-check", tuple(f.sha256 for f in fetches))
        )
        if failed is not None and ds.entry.history is not None:
            failed.extend(staged.quality.caveats())
        return unchecked_message(
            ds.id, staged.quality.as_dict(), expected=expected_ids(ds.contract), publisher=ds.entry.publisher
        )
    except duckdb.Error as e:
        return f"its models could not run over these pages ({type(e).__name__})"
    finally:
        con.close()


class _Nothing:
    def __enter__(self) -> None:
        return None

    def __exit__(self, *exc: object) -> None:
        return None
