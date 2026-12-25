"""Weekly sitemap snapshots, kept on Hugging Face so the crawlers know which publisher pages exist and changed.

A publisher's sitemap lists every page it serves, with the date each last changed. Taking one copy a week and
comparing it with the last gives the crawlers their queue: pages that are new, changed or gone. Nothing here is
data about people; a sitemap is a public index of a website.

Copies go to a private Hugging Face dataset (default `<HDR_PRIVATE_HF_OWNER>/health-data-registry-ops-sitemaps`,
named by naming.py), never to git:

    sitemaps/<host>/<name>/<YYYY-MM-DD>.xml.gz    the sitemap as fetched (gzipped), one per run
    sitemaps/<host>/<name>/<YYYY-MM-DD>.json      every page and its lastmod from that day's run, plus provenance
    sitemaps/<host>/<name>/latest.json            the same, for the newest run
    sitemaps/<host>/<name>/<YYYY-MM-DD>.diff.json pages new, changed and removed since the last run on an earlier
                                                  day; a second run the same day diffs against that same earlier
                                                  run, so the day's diff is never emptied

Two fetchers, both reading robots.txt first, both at least PACE_S (10 s) apart per host, and both sending the
repo's own honest user agent:

- `browser` (the default): headless Chromium through `browser_fetch.py`. Some government sites' edge network
  refuses plain HTTPS clients from cloud servers, and serves the same public sitemap to a real browser. The
  maintainer allowed this on government hosts, under stop conditions (docs/adr/0013).
- `http`: the guarded fetcher (`fetch.py`), for hosts that answer it, or where the browser fetcher isn't
  installed yet.

Which sitemaps: the ``sitemaps`` list of the private settings file dashboard_scan.yaml (private_settings.py);
nothing is listed here. A seed is fetched only from a government host (registry.is_government_host), whatever
the settings name. Child sitemaps must be HTTPS on the seed's own host.

A refusal (a 401/403/429, an edge "Access Denied" or challenge page, a CAPTCHA, a robots.txt that disallows the
path or that the host refuses to show) is final: the seed is reported as not taken and nothing is retried another
way. A maintainer can instead upload a copy they downloaded in their own browser (`--from-file`). This job never
disguises itself.

Run it with `health-data-registry sitemaps snapshot --help`. Uploading needs HF_TOKEN with write access.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import importlib
import io
import json
import os
import re
import sys
import time
import zlib
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from xml.etree import ElementTree

# private_settings is imported only where the seeds are read: parsing a sitemap needs neither it nor the Hub, and the
# fuzz build (Python 3.11, fuzz/requirements.txt's wheels) bundles this module to fuzz the parser.
from health_data_registry import naming
from health_data_registry.access import HostPace
from health_data_registry.crawl import Robots
from health_data_registry.fetch import FetchRefused
from health_data_registry.registry import is_government_host

OPS_JOB = "sitemaps"
BROWSER_MODULE = "health_data_registry.browser_fetch"
FETCHERS = ("browser", "http")
NS = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
MAX_SITEMAP_BYTES = 100_000_000
# The sitemaps protocol caps one sitemap at 50 MB uncompressed (sitemaps.org/protocol.html); a gzipped sitemap is
# never expanded past it.
MAX_UNCOMPRESSED_BYTES = 52_428_800
MAX_CHILD_SITEMAPS = 200
# The government-host policy (ADR 0013): at least this many seconds between two requests to one host.
PACE_S = 10.0
# The most seeds one run takes, and how long it goes on asking: no setting can raise either. RUN_MINUTES is well
# inside the workflow's job timeout, so what was taken is uploaded before GitHub would cancel the job.
MAX_SEEDS = 10
RUN_MINUTES = 90


@dataclass(frozen=True)
class Seed:
    """One sitemap to follow: `name` is a short stable label, `url` the sitemap's address."""

    name: str
    url: str

    @property
    def host(self) -> str:
        return (urlsplit(self.url).hostname or "").lower()


class SitemapError(ValueError):
    """A sitemap that can't be read as one; nothing is uploaded for it. The message may quote a name or an address,
    so a public log is given `public` instead."""

    def __init__(self, message: str, *, public: str = "the answer isn't a usable sitemap") -> None:
        super().__init__(message)
        self.public = public


class BrowserUnavailable(RuntimeError):
    """The browser fetcher isn't part of this install yet."""


@dataclass(frozen=True)
class Page:
    loc: str
    lastmod: str | None


@dataclass
class Snapshot:
    seed: Seed
    taken_on: date
    raw: bytes  # the sitemap bytes as fetched (an index's children are concatenated in order)
    pages: list[Page]
    retrieved_at: datetime
    source: str  # "publisher" or "maintainer_file"
    sha256: str = field(init=False)
    settings: dict[str, str | None] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.sha256 = hashlib.sha256(self.raw).hexdigest()


def _gunzip(content: bytes) -> bytes:
    """A gzipped sitemap, expanded no further than MAX_UNCOMPRESSED_BYTES; a damaged file is a SitemapError."""
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(content)) as fh:
            out = fh.read(MAX_UNCOMPRESSED_BYTES + 1)
    except (OSError, EOFError, zlib.error) as e:
        raise SitemapError(f"a damaged gzip file: {e}") from e
    if len(out) > MAX_UNCOMPRESSED_BYTES:
        raise SitemapError(f"expands past {MAX_UNCOMPRESSED_BYTES} bytes, the sitemaps protocol's limit")
    return out


def parse(content: bytes) -> tuple[list[Page], list[str]]:
    """The pages of a <urlset>, or the child sitemap URLs of a <sitemapindex>. Raises SitemapError otherwise."""
    if content[:2] == b"\x1f\x8b":
        content = _gunzip(content)
    elif len(content) > MAX_UNCOMPRESSED_BYTES:
        raise SitemapError(f"larger than {MAX_UNCOMPRESSED_BYTES} bytes, the sitemaps protocol's limit")
    if content[:512].lstrip().lower().startswith((b"<!doctype html", b"<html")):
        # An edge "Access Denied" or challenge page, or a CAPTCHA: a block, never retried another way (ADR 0013).
        blocked = "the host answered with a web page, not a sitemap (an access-denied or challenge page)"
        raise SitemapError(blocked, public=blocked)
    try:
        root = ElementTree.fromstring(content)  # noqa: S314 - stdlib parser; no DTDs or external entities in sitemaps
    except (ElementTree.ParseError, LookupError, ValueError) as e:
        # The last two: an encoding named in the XML declaration that Python doesn't know, or can't read as XML.
        raise SitemapError(f"not XML: {e}") from e
    tag = root.tag.removeprefix(NS)
    if tag == "urlset":
        pages = []
        for u in root.iter(f"{NS}url"):
            loc = (u.findtext(f"{NS}loc") or "").strip()
            if loc:
                lastmod = (u.findtext(f"{NS}lastmod") or "").strip() or None
                pages.append(Page(loc, lastmod))
        return pages, []
    if tag == "sitemapindex":
        children = [(s.findtext(f"{NS}loc") or "").strip() for s in root.iter(f"{NS}sitemap")]
        return [], [c for c in children if c]
    raise SitemapError(f"expected <urlset> or <sitemapindex>, found <{tag}>")


Getter = Callable[[str], tuple[bytes, datetime]]


def take(seed: Seed, get: Getter, *, today: date) -> Snapshot:
    """Fetch one seed's sitemap, following a sitemap index to its children on the same host."""
    content, when = get(seed.url)
    pages, children = parse(content)
    raw = content
    if children:
        if len(children) > MAX_CHILD_SITEMAPS:
            raise SitemapError(
                f"{seed.url} lists {len(children)} child sitemaps, more than {MAX_CHILD_SITEMAPS}",
                public=f"it lists more than {MAX_CHILD_SITEMAPS} child sitemaps",
            )
        parts = [content]
        for child in children:
            where = urlsplit(child)
            if where.scheme != "https":
                raise SitemapError(
                    f"{seed.url} points to a sitemap that is not HTTPS: {child}",
                    public="it points to a child sitemap that is not HTTPS",
                )
            if (where.hostname or "").lower() != seed.host:
                raise SitemapError(
                    f"{seed.url} points to a sitemap on another host: {child}",
                    public="it points to a child sitemap on another host",
                )
            body, _ = get(child)
            child_pages, grandchildren = parse(body)
            if grandchildren:
                raise SitemapError(
                    f"{child} is itself an index; nested indexes aren't followed",
                    public="a child sitemap is itself an index; nested indexes aren't followed",
                )
            pages.extend(child_pages)
            parts.append(body)
        raw = b"\n".join(parts)
    if not pages:
        raise SitemapError(f"{seed.url} lists no pages", public="it lists no pages")
    return Snapshot(seed, today, raw, pages, when, "publisher")


def from_file(seed: Seed, path: Path, *, today: date) -> Snapshot:
    """A sitemap a maintainer downloaded in their own browser (when the publisher refuses automated access)."""
    content = path.read_bytes()
    pages, children = parse(content)
    if children:
        advice = "is a sitemap index; download each child sitemap it lists instead"
        raise SitemapError(f"{path} {advice}", public=f"the --from-file file {advice}")
    if not pages:
        raise SitemapError(f"{path} lists no pages", public="the --from-file file lists no pages")
    return Snapshot(seed, today, content, pages, datetime.now(UTC), "maintainer_file")


def diff(previous: Sequence[Page] | None, current: Sequence[Page]) -> dict[str, list[str]]:
    """Pages new, changed (lastmod moved) and removed since the previous snapshot. No previous: all are new."""
    before = {p.loc: p.lastmod for p in previous or ()}
    after = {p.loc: p.lastmod for p in current}
    return {
        "new": sorted(set(after) - set(before)),
        "changed": sorted(loc for loc in set(after) & set(before) if after[loc] != before[loc]),
        "removed": sorted(set(before) - set(after)),
    }


def _prefix(seed: Seed) -> str:
    return f"sitemaps/{seed.host}/{seed.name}"


def latest_document(snap: Snapshot) -> dict[str, Any]:
    return {
        "seed": snap.seed.name,
        "url": snap.seed.url,
        "taken_on": snap.taken_on.isoformat(),
        "retrieved_at": snap.retrieved_at.isoformat(),
        "source": snap.source,
        "sha256": snap.sha256,
        "settings": snap.settings,
        "pages": [{"loc": p.loc, "lastmod": p.lastmod} for p in snap.pages],
    }


def _hub_json(api: Any, repo_id: str, path: str) -> dict[str, Any] | None:
    from huggingface_hub.errors import EntryNotFoundError, RepositoryNotFoundError

    try:
        local = api.hf_hub_download(repo_id, path, repo_type="dataset")
    except (EntryNotFoundError, RepositoryNotFoundError):
        return None
    doc: dict[str, Any] = json.loads(Path(local).read_text(encoding="utf-8"))
    return doc


def previous_pages(api: Any, repo_id: str, seed: Seed, today: date) -> tuple[list[Page] | None, str | None]:
    """The pages and date of the newest snapshot taken BEFORE `today`; (None, None) when there isn't one.

    latest.json is that snapshot unless a run already happened today; then its `previous_taken_on` names the
    earlier day, whose dated page list is read instead. A second run on one day so diffs against the same earlier
    run as the first, and the day's diff keeps every page the first run found.
    """
    doc = _hub_json(api, repo_id, f"{_prefix(seed)}/latest.json")
    if doc is not None and doc.get("taken_on", "") >= today.isoformat():
        before = doc.get("previous_taken_on")
        doc = _hub_json(api, repo_id, f"{_prefix(seed)}/{before}.json") if before else None
    if doc is None:
        return None, None
    return [Page(p["loc"], p.get("lastmod")) for p in doc["pages"]], doc.get("taken_on")


def upload(
    api: Any, repo_id: str, snaps: Iterable[Snapshot], *, run: Mapping[str, Any] | None = None
) -> list[dict[str, Any]]:
    """One commit per run: each snapshot's gzipped sitemap, page lists and diff, and `run`, the record of what was
    and wasn't taken and why (runs/<time>.json). Returns the diffs."""
    from huggingface_hub import CommitOperationAdd

    # Created private on the first run if missing; an existing dataset that is public is never written to.
    try:
        naming.assert_private(api, repo_id)
    except naming.NotPrivate as e:
        raise SitemapError(str(e), public=str(e)) from e  # names only the dataset, which naming.py fixes
    ops, summary = [], []
    for snap in snaps:
        prefix = _prefix(snap.seed)
        day = snap.taken_on.isoformat()
        before, since = previous_pages(api, repo_id, snap.seed, snap.taken_on)
        change = diff(before, snap.pages)
        report = {"seed": snap.seed.name, "taken_on": day, "pages": len(snap.pages)}
        report.update({k: len(v) for k, v in change.items()})
        summary.append(report)
        page_list = json.dumps(latest_document(snap) | {"previous_taken_on": since}, indent=1).encode()
        files = {
            f"{prefix}/{day}.xml.gz": gzip.compress(snap.raw, mtime=0),
            f"{prefix}/{day}.json": page_list,
            f"{prefix}/latest.json": page_list,
            f"{prefix}/{day}.diff.json": json.dumps(
                {"taken_on": day, "since": since, **change}, indent=1
            ).encode(),
        }
        ops += [CommitOperationAdd(path_in_repo=p, path_or_fileobj=b) for p, b in files.items()]
    took = ", ".join(f"{r['seed']} {r['taken_on']}" for r in summary)
    message = f"Sitemap snapshots {took}" if summary else "Sitemap run record: nothing taken"
    if run is not None:
        record = json.dumps(run, indent=1).encode()
        ops.append(CommitOperationAdd(path_in_repo=f"runs/{run['run_at']}.json", path_or_fileobj=record))
    if ops:
        api.create_commit(repo_id=repo_id, repo_type="dataset", operations=ops, commit_message=message)
    return summary


_SEED_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_HOST = re.compile(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+")


def load_seeds(
    folder: Path | None = None, *, stored_login: bool = False
) -> tuple[tuple[Seed, ...], dict[str, str | None]]:
    """The seed sitemaps of the private settings (the ``sitemaps`` list of dashboard_scan.yaml; its other keys
    belong to other jobs), with that file's record. Read from `folder`, else HDR_SETTINGS_DIR, else the private
    dataset with HF_TOKEN (`stored_login`: or the machine's Hugging Face login). Each must be an HTTPS address with a
    plain host: nothing here has a default. No refusal here quotes a value of the file."""
    from health_data_registry import private_settings
    from health_data_registry.registry import load_yaml

    source = private_settings.read(
        private_settings.DASHBOARD_SCAN,
        folder=folder,
        token_env=private_settings.JOB_ENV,
        stored_login=stored_login,
    )
    where = private_settings.DASHBOARD_SCAN
    try:
        doc = load_yaml(source.text)
    except Exception as e:  # from None: a parser's own message quotes the text
        raise SitemapError(f"{where} can't be read ({type(e).__name__})") from None
    entries = doc.get("sitemaps") if isinstance(doc, dict) else None
    if not isinstance(entries, list) or not 1 <= len(entries) <= MAX_SEEDS:
        raise SitemapError(f"{where} must list 1 to {MAX_SEEDS} sitemaps")
    seeds: dict[str, Seed] = {}
    for n, entry in enumerate(entries, 1):
        seed = _seed(entry, f"{where}: sitemap {n}")
        if seed.name in seeds:
            raise SitemapError(f"{where}: sitemap {n} repeats an earlier name")
        seeds[seed.name] = seed
    return tuple(seeds.values()), source.record()


def _seed(entry: object, at: str) -> Seed:
    if not isinstance(entry, dict) or not {"name", "url"} <= set(entry) <= {"name", "url", "scan"}:
        raise SitemapError(f"{at} must have a name, a url and, if wanted, scan")
    name, url = entry["name"], entry["url"]
    if not isinstance(name, str) or not _SEED_NAME.fullmatch(name):
        raise SitemapError(f"{at} needs its own plain name")
    if not isinstance(url, str) or not url.startswith("https://") or not _https_host(url):
        raise SitemapError(f"{at}: the url must be an https address with a plain host")
    return Seed(name, url)


def _https_host(url: str) -> bool:
    """A host name alone: no login, no port other than HTTPS's, nothing a suffix check could be fooled by."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    return port in (None, 443) and bool(_HOST.fullmatch(parts.netloc.lower().removesuffix(":443")))


def allowed_hosts(seeds: Iterable[Seed]) -> frozenset[str]:
    """The seed hosts that may be fetched: government hosts only (registry.is_government_host), whatever the
    settings name."""
    return frozenset(s.host for s in seeds if is_government_host(s.host))


class Pace(HostPace):
    """At least PACE_S seconds between two requests to one host (ADR 0013): the shared core's HostPace."""

    def __init__(
        self,
        seconds: float = PACE_S,
        *,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__(seconds, sleep=sleep, clock=clock)


def publisher_getter(*, hosts: frozenset[str], pace: Pace | None = None) -> Getter:
    """Plain HTTPS: robots.txt first, then the guarded fetcher, with the repo's honest user agent."""
    from health_data_registry.fetch import fetch

    allowed = hosts
    robots = Robots(allowed)
    paced = pace or Pace()

    def get(url: str) -> tuple[bytes, datetime]:
        robots.wait_turn(url)
        paced.wait(url)
        r = fetch(url, allowed_hosts=allowed, max_bytes=MAX_SITEMAP_BYTES)
        if r.status != 200:
            raise SitemapError(
                f"{url} answered with status {r.status}",
                public=f"the publisher answered with status {r.status}",
            )
        return r.content, r.retrieved_at

    return get


Reader = Callable[[str], tuple[bytes, datetime]]


# The only answers for robots.txt that mean "there is no robots.txt", so everything is allowed (RFC 9309).
ROBOTS_ABSENT = frozenset({404, 410})
# Answers that are a refusal: the seed is not taken (ADR 0013).
ROBOTS_REFUSED = frozenset({401, 403, 429})


class BrowserRobots(Robots):
    """crawl.Robots (the one access-policy core), with robots.txt read by the same browser as the sitemap and
    ADR 0013's stop rule (``stop_on_refused_robots``) until that record is amended.

    Only a 404 or 410 for robots.txt allows everything. A 401, 403 or 429 (as "http_error" or "blocked") raises
    FetchRefused("blocked"), and any other refusal or a 5xx is raised as it came: the seed is not taken.
    """

    def __init__(self, hosts: frozenset[str], read: Reader, **kw: Any) -> None:
        super().__init__(hosts, stop_on_refused_robots=True, **kw)
        self.read = read

    def _fetch_robots(self, host: str) -> tuple[int, bytes, float | None] | None:
        try:
            body, _ = self.read(f"https://{host}/robots.txt")
        except FetchRefused as e:
            if e.code == "http_error" and e.status in ROBOTS_ABSENT | ROBOTS_REFUSED:
                return e.status, b"", e.retry_after
            raise
        return 200, body, None


def browser_getter(*, hosts: frozenset[str], module: Any = None, pace: Pace | None = None) -> Getter:
    """Headless Chromium (browser_fetch.py) with the honest user agent; robots.txt read the same way first."""
    if module is None:
        try:
            module = importlib.import_module(BROWSER_MODULE)
        except ImportError as e:
            raise BrowserUnavailable(
                "The browser fetcher isn't in this version yet. Use --fetcher http, or wait for it to be merged."
            ) from e
    allowed = hosts
    paced = pace or Pace()

    def read(url: str) -> tuple[bytes, datetime]:
        paced.wait(url)
        page = module.browser_fetch(url, allowed_hosts=allowed, max_bytes=MAX_SITEMAP_BYTES).page
        return page.content, page.retrieved_at

    robots = BrowserRobots(allowed, read)

    def get(url: str) -> tuple[bytes, datetime]:
        robots.wait_turn(url)
        return read(url)

    return get


def add_arguments(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--repo",
        help="Hugging Face dataset to write to (private; default: <HDR_PRIVATE_HF_OWNER>'s ops-sitemaps)",
    )
    p.add_argument("--seed", action="append", help="only these seed names (default: all)")
    p.add_argument(
        "--settings",
        type=Path,
        help="a folder holding dashboard_scan.yaml (default: HDR_SETTINGS_DIR, else HF_TOKEN)",
    )
    p.add_argument(
        "--fetcher", choices=FETCHERS, default="browser",
        help="browser (headless Chromium, the default) or http (plain HTTPS, refused by some hosts)",
    )  # fmt: skip
    p.add_argument(
        "--from-file", action="append", default=[], metavar="NAME=PATH",
        help="use a sitemap a maintainer downloaded for seed NAME instead of fetching it (NAME must be chosen)",
    )  # fmt: skip


def default_repo() -> str:
    """The sitemap dataset of HDR_PRIVATE_HF_OWNER (else jtouley), read when the command runs."""
    return naming.ops_dataset(OPS_JOB, naming.private_owner())


def checked_repo(repo_id: str) -> str:
    """`repo_id` if it is `<owner>/health-data-registry-ops-sitemaps` (naming.py); ValueError otherwise."""
    who, _, _ = repo_id.partition("/")
    try:
        want = naming.ops_dataset(OPS_JOB, who)
    except naming.BadName as e:
        raise ValueError(f"{repo_id!r}: {e}") from e
    if repo_id != want:
        raise ValueError(f"{repo_id!r} is not the sitemap dataset; use {want} (docs/dev/naming.md)")
    return repo_id


def _record_settings(snaps: Iterable[Snapshot], settings: dict[str, str | None]) -> None:
    """The settings file this run read, on each snapshot's record and in the log."""
    for snap in snaps:
        snap.settings = settings
    print(f"settings: {settings['file']} sha256 {settings['sha256']}, dataset commit {settings['commit']}")


def snapshot(
    args: argparse.Namespace,
    *,
    api: Any = None,
    get: Getter | None = None,
    error: Callable[[str], Any],
    clock: Callable[[], float] = time.monotonic,
) -> int:
    """Take every chosen seed, upload what was taken and the run's record in one commit. 0: all taken; 1: one or more
    not taken; 2: the command was asked for something it can't do; 3: the settings can't be used.

    What it prints goes into a public log, step summary, artifact and issue: a sitemap is named by its position in
    the settings and a plain reason, never by name, host or address. Those are in the private dataset's run record."""
    from health_data_registry import private_settings

    with private_settings.quiet_logs():
        try:
            return _snapshot(args, api=api, get=get, error=error, clock=clock)
        except Exception as e:  # a traceback's message could quote a name or an address
            print(f"The run stopped: {private_settings.where(e)}.", file=sys.stderr)
            return 1


def _snapshot(
    args: argparse.Namespace,
    *,
    api: Any,
    get: Getter | None,
    error: Callable[[str], Any],
    clock: Callable[[], float],
) -> int:
    from health_data_registry import private_settings

    deadline = clock() + RUN_MINUTES * 60
    try:
        repo = checked_repo(args.repo or default_repo())
    except ValueError as e:  # naming.BadName from HDR_PRIVATE_HF_OWNER is a ValueError too
        error(str(e))
        return 2
    try:
        listed, settings = load_seeds(args.settings, stored_login=bool(args.from_file))
    except (private_settings.SettingsUnavailable, SitemapError) as e:
        print(f"No sitemap was taken: {e}", file=sys.stderr)  # neither quotes a setting
        return private_settings.SETTINGS_FAILED
    chosen = _chosen(listed, args, error)
    if chosen is None:
        return 2
    seeds, files = chosen
    at = {s.name: (n, len(listed)) for n, s in enumerate(listed, 1)}
    try:
        snaps, outcomes = _take_all(
            seeds, files, at, get=get, fetcher=args.fetcher, until=deadline, clock=clock
        )
    except BrowserUnavailable as e:
        print(str(e), file=sys.stderr)
        return 2
    _record_settings(snaps, settings)
    _publish(api, repo, snaps, outcomes, settings, at)
    return 0 if len(snaps) == len(seeds) else 1


def _chosen(
    listed: Sequence[Seed], args: argparse.Namespace, error: Callable[[str], Any]
) -> tuple[list[Seed], dict[str, Path]] | None:
    """The seeds --seed chose (all without it) and the --from-file paths by seed name; None after `error`."""
    seeds = {s.name: s for s in listed}
    files: dict[str, Path] = {}
    for item in args.from_file:
        name, eq, path = item.partition("=")
        if not eq or not name or not path.strip():
            error("--from-file: give it as NAME=PATH, e.g. demo=~/Downloads/sitemap.xml")
            return None
        files[name] = Path(path).expanduser()
    unknown = (set(args.seed or []) | set(files)) - set(seeds)
    if unknown:
        error(f"unknown seed: {len(unknown)} of the names given aren't in the settings")
        return None
    chosen = [seeds[n] for n in (args.seed or seeds)]
    if set(files) - {s.name for s in chosen}:
        error("--from-file names a sitemap that --seed leaves out; add --seed for it, or drop --seed")
        return None
    return chosen, files


def _take_all(
    seeds: Sequence[Seed],
    files: Mapping[str, Path],
    at: Mapping[str, tuple[int, int]],
    *,
    get: Getter | None,
    fetcher: str,
    until: float,
    clock: Callable[[], float],
) -> tuple[list[Snapshot], list[dict[str, Any]]]:
    """Each seed's snapshot, and what came of each. One getter, so one pace per host, serves the whole run."""
    allowed = allowed_hosts(seeds)
    today = datetime.now(UTC).date()
    snaps: list[Snapshot] = []
    outcomes: list[dict[str, Any]] = []
    getter = get
    for seed in seeds:
        position, of = at[seed.name]
        outcome = {"position": position, "of": of, "seed": seed.name, "url": seed.url, "status": "taken"}
        outcomes.append(outcome)
        try:
            if seed.host not in allowed:
                never = "its host isn't a government host, so it is never fetched"
                raise SitemapError(
                    f"{seed.host} is not a government host, so it is never fetched", public=never
                )
            if seed.name in files:
                snaps.append(from_file(seed, files[seed.name], today=today))
                continue
            if getter is None:
                kind = browser_getter if fetcher == "browser" else publisher_getter
                getter = kind(hosts=allowed)
            snaps.append(take(seed, _timed(getter, until, clock), today=today))
        except BrowserUnavailable:
            raise
        except Exception as e:  # one seed's failure, whatever it is, doesn't cost the others
            reason = _public_reason(e)
            outcome |= {"status": "not taken", "reason": reason, "detail": str(getattr(e, "message", e))}
            print(f"sitemap {position} of {of}: not taken: {reason}", file=sys.stderr)
    return snaps, outcomes


def _timed(get: Getter, until: float, clock: Callable[[], float]) -> Getter:
    """`get`, refusing to ask once the run's minutes are over."""

    def timed(url: str) -> tuple[bytes, datetime]:
        if clock() > until:
            late = f"the run's {RUN_MINUTES} minutes were over before it was all asked for"
            raise SitemapError(f"{url}: {late}", public=late)
        return get(url)

    return timed


def _public_reason(e: Exception) -> str:
    """Why a seed wasn't taken, in words that name no sitemap, host or address."""
    from health_data_registry import private_settings

    if isinstance(e, SitemapError):
        return e.public
    if isinstance(e, FetchRefused):
        status = f", status {e.status}" if e.status else ""
        return f"the publisher refused it or it couldn't be fetched ({e.code}{status})"
    if isinstance(e, OSError):
        return f"a file or the network couldn't be read ({type(e).__name__})"
    return private_settings.where(e)


def _publish(
    api: Any,
    repo: str,
    snaps: Sequence[Snapshot],
    outcomes: Sequence[Mapping[str, Any]],
    settings: Mapping[str, str | None],
    at: Mapping[str, tuple[int, int]],
) -> None:
    if api is None:
        from huggingface_hub import HfApi

        api = HfApi(token=os.environ.get("HF_TOKEN") or None)
    run = {
        "run_at": datetime.now(UTC).strftime("%Y-%m-%dT%H%M%SZ"),
        "settings": dict(settings),
        "sitemaps": list(outcomes),
    }
    for r in upload(api, repo, snaps, run=run):
        position, of = at[r["seed"]]
        print(
            f"sitemap {position} of {of}, taken {r['taken_on']}: {r['pages']} pages; "
            f"{r['new']} new, {r['changed']} changed, {r['removed']} removed"
        )


def main(argv: Sequence[str] | None = None, *, api: Any = None, get: Getter | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="python -m health_data_registry.sitemaps", description=__doc__.split("\n")[0]
    )
    add_arguments(p)
    return snapshot(p.parse_args(argv), api=api, get=get, error=p.error)


if __name__ == "__main__":
    raise SystemExit(main())
