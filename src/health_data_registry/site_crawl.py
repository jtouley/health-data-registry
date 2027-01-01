"""Every link on every page of each site the link settings name, until none is left (#1293).

The crawl jobs that follow the dashboard scan (crawl_jobs.py) use its page loader (dashboard_scan.PageRun): the
same browser, pace, robots.txt policy, refusal stop. Each job reads one group of sites, taking them in turn by their
caps, so the waits overlap and one large site can't crowd out the rest. Caps are per run; what is left waits for the next one.
A page's score and words set the order it is opened in, never whether it is.

What it knows is one SQLite file in the private ops dataset (``links/latest/inventory.sqlite``): every link, the
pages it is on, the page queue, the sites that joined and the address patterns set aside. ``coverage.json`` beside
it says, per site, how far it has got. Nothing printed names an address.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import sqlite3
import sys
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, timedelta
from pathlib import Path
from typing import Final
from urllib.parse import parse_qsl, unquote, urlsplit

from health_data_registry import dashboard_scan as ds
from health_data_registry import discovery
from health_data_registry import link_finder as lf
from health_data_registry.registry import is_government_host
from health_data_registry.source_config import Fetching

MAX_SEGMENTS: Final = 12  # a deeper path is a page linking into itself, again and again
_DIGITS: Final = re.compile(r"\d+")
ELSEWHERE: Final = "start page is on a host outside the site's (such as its website vendor's)"
RETRIES: Final = 2  # a server error or timeout is asked again this often in the same run
RETRY_WAIT_S: Final = 300  # before the first retry, and twice this before the second
_SCHEMA: Final = """
CREATE TABLE IF NOT EXISTS links(url TEXT PRIMARY KEY, text TEXT, heading TEXT, page_title TEXT, page_url TEXT,
  kind TEXT, first_seen TEXT);
CREATE TABLE IF NOT EXISTS seen(url TEXT, page_url TEXT, PRIMARY KEY(url, page_url));
CREATE TABLE IF NOT EXISTS pages(url TEXT PRIMARY KEY, site TEXT, tier INTEGER, score REAL DEFAULT -1,
  seq INTEGER, state TEXT DEFAULT 'queued', opened_on TEXT, lastmod TEXT, reason TEXT);
CREATE INDEX IF NOT EXISTS pages_queue ON pages(site, state, (opened_on IS NOT NULL), tier, score DESC, seq);
CREATE INDEX IF NOT EXISTS seen_page ON seen(page_url);
CREATE TABLE IF NOT EXISTS sites(site TEXT PRIMARY KEY, start TEXT, joined_on TEXT, refused_on TEXT);
CREATE TABLE IF NOT EXISTS patterns(pattern TEXT PRIMARY KEY, site TEXT, queued INTEGER, set_aside INTEGER);
CREATE TABLE IF NOT EXISTS for_person(host TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS elsewhere(site TEXT PRIMARY KEY, settings TEXT);
CREATE TABLE IF NOT EXISTS counted(site TEXT, day TEXT, opened INTEGER, PRIMARY KEY(site, day));
CREATE TABLE IF NOT EXISTS part_group(name TEXT PRIMARY KEY, opened INTEGER DEFAULT 0);
"""

# A part's rows: everything it newly found, then how far its own group's sites got.
_TAKE_ALL: Final = (
    "INSERT OR IGNORE INTO links SELECT * FROM part.links",
    "INSERT OR IGNORE INTO seen SELECT * FROM part.seen",
    "INSERT OR IGNORE INTO pages SELECT * FROM part.pages",
    "INSERT OR IGNORE INTO for_person SELECT * FROM part.for_person",
    "UPDATE links SET kind = 'file' WHERE url IN (SELECT url FROM part.links WHERE kind = 'file')",
)
_UNKEPT: Final = {
    "links": "DELETE FROM links WHERE url LIKE 'mailto:%' OR url LIKE 'tel:%'",
    "seen": "DELETE FROM seen WHERE url LIKE 'mailto:%' OR url LIKE 'tel:%'",
}
_TWIN: Final = {
    "pages": "SELECT 1 FROM pages WHERE url = ?",
    "links": "SELECT 1 FROM links WHERE url = ?",
}
_TAKE_SITE: Final = (
    "INSERT OR REPLACE INTO pages SELECT * FROM part.pages WHERE site = ?",
    "INSERT OR REPLACE INTO patterns SELECT * FROM part.patterns WHERE site = ?",
    "INSERT OR REPLACE INTO sites SELECT * FROM part.sites WHERE site = ?",
    "INSERT OR REPLACE INTO counted SELECT * FROM part.counted WHERE site = ?",
    "INSERT OR REPLACE INTO elsewhere SELECT * FROM part.elsewhere WHERE site = ?",
)


@dataclass(frozen=True)
class Site:
    name: str  # its main host
    hosts: frozenset[str]
    start: tuple[str, ...]
    health: tuple[str, ...]
    cap: int
    sitemap: str | None = None
    group: str = "main"
    vendor: lf.Folder | None = None  # its folder on its website vendor's host

    def owns(self, url: str) -> bool:
        return (urlsplit(url).hostname or "") in self.hosts or (
            self.vendor is not None and self.vendor.holds(url)
        )

    def reads(self) -> frozenset[str]:
        """Every host a load for this site may ask."""
        return self.hosts if self.vendor is None else self.hosts | {self.vendor.host}

    def fingerprint(self) -> str:
        """Of what decides where this site's pages may lead: another one and a start page is worth asking again."""
        said = [sorted(self.hosts), self.start, self.vendor and [self.vendor.host, self.vendor.prefix]]
        return hashlib.sha256(json.dumps(said).encode()).hexdigest()[:12]


def pattern_of(url: str) -> str:
    """The address with its numbers and query values taken out: what an endless run of pages has in common."""
    parts = urlsplit(url)
    query = "&".join(sorted({k for k, _ in parse_qsl(parts.query, keep_blank_values=True)}))
    path = f"{parts.hostname}{_DIGITS.sub('#', parts.path)}"
    return f"{path}?{query}" if query else path


class Inventory:
    def __init__(
        self,
        settings: lf.Settings,
        scan: ds.Config,
        *,
        out: Path,
        previous: Path | None,
        sitemaps: Path | None,
        today: str,
        crawling: bool = False,
    ) -> None:
        """``crawling``: a crawl job's part, which takes the inventory as the scan left it; otherwise the scan's,
        which also learns from the last scores, seeds the sites and queues what is due again."""
        self.settings, self.scan, self.today = settings, scan, today
        self.only: Callable[[str], bool] | None = None  # a replay: the pages it has a kept copy of
        self.tries: Counter[str] = Counter()
        self.later: list[tuple[float, str]] = []  # when a page that failed for the moment is asked again
        self.path = out / lf.INVENTORY
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if previous is not None and previous != out and (previous / lf.INVENTORY).is_file():
            shutil.copyfile(previous / lf.INVENTORY, self.path)
        self.db = sqlite3.connect(self.path)
        self.db.executescript(_SCHEMA)
        self.seq = int(self.db.execute("SELECT COALESCE(MAX(seq), 0) FROM pages").fetchone()[0])
        self.sites = self._configured()
        for name, start in self.db.execute(
            "SELECT site, start FROM sites WHERE joined_on IS NOT NULL"
        ).fetchall():
            if name not in self.sites and self._may_join(urlsplit(start).hostname or ""):
                self._joined(name, start)
        if not crawling:
            if previous is not None:
                self._learn(previous)
            for site in list(self.sites.values()):
                self._seed(site, sitemaps)
            if previous is not None:
                self._files(previous)
            self._reopen()
        self.db.commit()

    # ------------------------------------------------------------------------------------------------- the sites

    def _may_open(self, host: str) -> bool:
        return host not in self.scan.skip_hosts and is_government_host(host)

    def _configured(self) -> dict[str, Site]:
        out: dict[str, Site] = {}
        for s in self.settings.sites:
            hosts = frozenset(h for x in (s.host, *s.aliases) for h in lf.variants(x) if self._may_open(h))
            if hosts:
                vendor = lf.Folder.parse(s.vendor_folder) if s.vendor_folder else None
                if vendor is not None and vendor.host in self.scan.skip_hosts:
                    vendor = None
                out[s.host] = Site(
                    s.host, hosts, tuple(s.start), tuple(s.health), s.cap, s.sitemap, s.group, vendor
                )
        return out

    def _site_of(self, url: str) -> Site | None:
        return next((s for s in self.sites.values() if s.owns(url)), None)

    def hosts(self) -> frozenset[str]:
        return frozenset(h for s in self.sites.values() for h in s.reads())

    def _may_join(self, host: str) -> bool:
        """Whether today's settings let this host be a joined site: asked again for one already joined."""
        join = self.settings.join
        return (
            join is not None
            and not host.endswith(tuple(join.never))
            and host.endswith(tuple(join.suffixes))
            and self._may_open(host)
        )

    def _joined(self, name: str, start: str) -> None:
        join = self.settings.join
        if join is not None:
            self.sites[name] = Site(
                name, frozenset(h for h in lf.variants(name) if self._may_open(h)), (start,), (), join.cap,
                group=join.group,
            )  # fmt: skip

    def _learn(self, previous: Path) -> None:
        """What the screen's answers change: the order of the queue, and new public-health sites."""
        rows = discovery.read_csv(previous / lf.SCORED_CSV)
        self.db.executemany(
            "UPDATE pages SET score = ? WHERE url = ?",
            [(lf.as_score(r.get(lf.SCORE)), r["url"]) for r in rows if r.get(lf.SCORE)],
        )
        join = self.settings.join
        if join is None:
            return
        new = 0
        total = self.db.execute("SELECT COUNT(*) FROM sites WHERE joined_on IS NOT NULL").fetchone()[0]
        for row in sorted(rows, key=lambda r: -lf.as_score(r.get(lf.SITE_QUESTION))):
            url = row["url"]
            host = (urlsplit(url).hostname or "").lower()
            if (
                lf.as_score(row.get(lf.SITE_QUESTION)) < join.score
                or not url.startswith("https://")
                or self._site_of(url) is not None
                or host in self.scan.skip_hosts
                or host.endswith(tuple(join.never))  # nor is it listed for a person
                or not self._linked_from_health(url)
            ):
                continue
            if not self._may_join(host):
                self.db.execute("INSERT OR IGNORE INTO for_person VALUES (?)", (host,))
            elif new < join.max_new_per_run and total + new < join.max_joined:
                new += 1
                name = host.removeprefix("www.")
                start = f"https://{host}/"
                self.db.execute(
                    "INSERT OR IGNORE INTO sites(site, start, joined_on) VALUES (?, ?, ?)",
                    (name, start, self.today),
                )
                self._joined(name, start)

    def _linked_from_health(self, url: str) -> bool:
        found = self.db.execute(
            "SELECT 1 FROM seen JOIN pages ON pages.url = seen.page_url WHERE seen.url = ? AND pages.tier <= 0",
            (url,),
        ).fetchone()
        return found is not None

    # ------------------------------------------------------------------------------------------------- the queue

    def _rank(self) -> None:
        """Order what is queued by today's words."""
        queued = self.db.execute(
            "SELECT p.url, p.site, COALESCE(l.text, '') FROM pages p LEFT JOIN links l ON l.url = p.url "
            "WHERE p.state = 'queued'"
        ).fetchall()
        self.db.executemany(
            "UPDATE pages SET tier = ? WHERE url = ?",
            [
                (self._tier(self.sites[site], url, text), url)
                for url, site, text in queued
                if site in self.sites
            ],
        )

    def _tier(self, site: Site, url: str, text: str) -> int:
        """-1: an address or link text with a first word (publications, reports). 0: a health or data page.
        2: news and press releases, last. 1: the rest."""
        path = urlsplit(url).path
        words = f"{path} {text}".lower()
        if any(w in words for w in self.settings.last_words):
            return 2
        spaced = unquote(words).replace("-", " ").replace("_", " ")
        if any(w in spaced for w in self.settings.first_words):
            return -1
        health = any(path.startswith(p) for p in site.health) or any(
            w in words for w in self.settings.health_words
        )
        return 0 if health else 1

    def _endless(self, site: Site, url: str) -> bool:
        """Whether this address is one more of a generated run already at its cap; counted either way."""
        pattern = pattern_of(url)
        if "?" in pattern:
            cap = self.settings.query_cap
        elif "#" in pattern:
            cap = self.settings.number_cap
        else:
            cap = 0
        if urlsplit(url).path.count("/") > MAX_SEGMENTS:
            pattern, cap = f"{urlsplit(url).hostname}: too many folders", -1
        if cap == 0:
            return False
        row = self.db.execute("SELECT queued FROM patterns WHERE pattern = ?", (pattern,)).fetchone()
        over = cap < 0 or (row is not None and row[0] >= cap)
        self.db.execute(
            "INSERT INTO patterns VALUES (?, ?, ?, ?) ON CONFLICT(pattern) DO UPDATE SET "
            "queued = queued + excluded.queued, set_aside = set_aside + excluded.set_aside",
            (pattern, site.name, int(not over), int(over)),
        )
        return over

    def _twin(self, table: str, url: str) -> str:
        """``url`` as ``table`` already holds it under its ``www.`` or bare host, else as given."""
        query = _TWIN[table]
        other = lf.bare(url) if lf.bare(url) != url else url.replace("://", "://www.", 1)
        held = self.db.execute(query, (url,)).fetchone() is None
        return other if held and self.db.execute(query, (other,)).fetchone() is not None else url

    def queue(self, site: Site, url: str, text: str = "", *, lastmod: str | None = None) -> None:
        if not lf.openable(url):
            return
        url = self._twin("pages", url)
        known = self.db.execute("SELECT lastmod FROM pages WHERE url = ?", (url,)).fetchone()
        if known is not None:
            if lastmod and known[0] != lastmod:  # the publisher says it changed: opened again
                self.seq += 1
                self.db.execute(
                    "UPDATE pages SET lastmod = ?, state = 'queued', tier = COALESCE(tier, ?), "
                    "seq = COALESCE(seq, ?) WHERE url = ?",
                    (lastmod, self._tier(site, url, text), self.seq, url),
                )
            return
        # A pattern already over its cap was counted when first met; a listed page is the publisher's own, never a trap.
        if lastmod is None and self._endless(site, url):
            self.db.execute(
                "INSERT INTO pages(url, site, state) VALUES (?, ?, 'set aside')", (url, site.name)
            )
            return
        self.seq += 1
        self.db.execute(
            "INSERT INTO pages(url, site, tier, seq, lastmod) VALUES (?, ?, ?, ?, ?)",
            (url, site.name, self._tier(site, url, text), self.seq, lastmod),
        )

    def _seed(self, site: Site, sitemaps: Path | None) -> None:
        for start in site.start:
            if (url := lf.clean_address(start)) is not None:
                self.queue(site, url)
        listed = next((s for s in self.scan.sitemaps if s.name == site.sitemap), None)
        if listed is None or sitemaps is None:
            return
        for page in ds.read_sitemap_copy(
            ds.sitemap_copy_path(sitemaps, listed.host, listed.name), "a sitemap copy"
        ):
            url = lf.clean_address(page.loc)
            if (
                url is not None
                and urlsplit(url).hostname in site.hosts
                and lf.kind_of(url, self.scan) == "page"
            ):
                self.queue(site, url, lastmod=page.lastmod or "listed")

    def _reopen(self) -> None:
        """A page with no date from its publisher is opened again after recheck_days; a failed one too."""
        before = (date.fromisoformat(self.today) - timedelta(days=self.settings.recheck_days)).isoformat()
        self.db.execute(
            "UPDATE pages SET state = 'queued' WHERE state IN ('opened', 'failed', 'closed by robots.txt') AND opened_on <= ? "
            "AND (lastmod IS NULL OR state IN ('failed', 'closed by robots.txt'))",
            (before,),
        )
        # A start page that led to another host is asked again once the site's settings change.
        asked = dict(self.db.execute("SELECT site, settings FROM elsewhere").fetchall())
        self.db.executemany(
            "UPDATE pages SET state = 'queued', opened_on = NULL, reason = NULL "
            "WHERE site = ? AND state = 'failed' AND instr(reason, ?) = 1",
            [(n, ELSEWHERE) for n, s in self.sites.items() if asked.get(n) != s.fingerprint()],
        )
        # A page the last run couldn't reach is asked again in this one.
        self.db.execute(
            "UPDATE pages SET state = 'queued' WHERE state = 'unreachable' AND opened_on < ?", (self.today,)
        )

    # ------------------------------------------------------------------------------------------------- records

    def add(self, link: lf.Link) -> None:
        link = replace(link, url=self._twin("links", link.url))
        self.db.execute(
            "INSERT INTO links VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(url) DO UPDATE SET "
            "text = CASE WHEN text = '' THEN excluded.text ELSE text END",
            (link.url, link.text, link.heading, link.page_title, link.page_url, link.kind, link.first_seen),
        )
        self.db.execute("INSERT OR IGNORE INTO seen VALUES (?, ?)", (link.url, link.page_url))

    def _moved(self, site: Site, url: str, final: str) -> str:
        """``url`` led to ``final``: the page is filed there, and neither address is asked again."""
        final = self._twin("pages", final)
        if final == url:
            return url
        self.seq += 1
        self.db.execute(
            "INSERT OR IGNORE INTO pages(url, site, tier, seq) VALUES (?, ?, ?, ?)",
            (final, site.name, self._tier(site, final, ""), self.seq),
        )
        self.db.execute("UPDATE pages SET state = 'moved', opened_on = ? WHERE url = ?", (self.today, url))
        return final

    def read(self, url: str, body: bytes, lastmod: str | None = None, *, final: str | None = None) -> None:
        """Record every link on an opened page, queue the site's own pages among them, and mark the page.
        Links are read against ``final``, the address the page was read from after any redirect."""
        site = self._site_of(url)
        if site is not None and final is not None:
            url = self._moved(site, url, final)
        is_page = body.lstrip()[:1] == b"<"
        clicked = lf.clicked(body, url) if is_page else frozenset()
        for link in lf.links_on(body, url, self.scan, self.today) if is_page else []:
            self.add(link)
            own = site is not None and site.owns(link.url)
            follow = own and link.kind == "page" and link.url in clicked
            if site is not None and follow and link.url.startswith("https://"):
                self.queue(site, link.url, link.text)
        if not is_page:  # the address turned out to be a file: the trial reads it by its bytes
            self.db.execute("UPDATE links SET kind = 'file' WHERE url = ?", (url,))
        if site is not None:
            self.queue(site, url)
        self.db.execute(
            "UPDATE pages SET state = 'opened', opened_on = ?, lastmod = COALESCE(?, lastmod), reason = NULL "
            "WHERE url = ?",
            (self.today, lastmod, url),
        )
        self.db.commit()

    def _files(self, previous: Path) -> None:
        """The links inside the files the trial pulled."""
        for row in discovery.read_csv(previous / lf.FILE_LINKS_CSV):
            url = row["url"]
            self.add(lf.Link(row["page_url"], "", "", "", url, lf.kind_of(url, self.scan), self.today))

    # --------------------------------------------------------------------------------------------------- the run

    def _count(self, site: str, taken: Counter[str], one: int) -> None:
        taken[site] += one
        self.db.execute("INSERT OR REPLACE INTO counted VALUES (?, ?, ?)", (site, self.today, taken[site]))

    def _tidy(self) -> None:
        """What an inventory from before these rules still holds, and a killed job's waiting pages."""
        # An inventory from before the count was kept has it in its pages: taken before any is deleted.
        self.db.execute(
            "INSERT OR IGNORE INTO counted SELECT site, opened_on, COUNT(*) FROM pages WHERE opened_on = ? "
            "GROUP BY site",
            (self.today,),
        )
        # 6: mail and phone addresses an older run stored
        for table in ("links", "seen"):
            self.db.execute(_UNKEPT[table])
        self._rank()
        self.db.execute("UPDATE pages SET state = 'queued' WHERE state IN ('not saved', 'waiting')")
        self.db.execute("DELETE FROM links WHERE instr(lower(url), '/_api/') > 0")
        self.db.execute("DELETE FROM pages WHERE instr(lower(url), '/_api/') > 0")
        queued = self.db.execute("SELECT url FROM pages WHERE state = 'queued'").fetchall()
        self.db.executemany(
            "UPDATE pages SET state = 'set aside' WHERE url = ?",
            [(u,) for (u,) in queued if not lf.openable(u)],
        )

    def _due(self, run: ds.PageRun, sleep: Callable[[float], None], idle: bool) -> None:
        """Put back in the queue each page whose wait is over; with nothing else to do, wait for the next one."""
        if not self.later:
            return
        ready = min(when for when, _ in self.later)
        if idle and ready < run.stop_at:
            sleep(max(0.0, ready - run.clock()))
        for item in [i for i in self.later if i[0] <= max(run.clock(), ready if idle else 0.0)]:
            self.later.remove(item)
            self.db.execute("UPDATE pages SET state = 'queued' WHERE url = ?", (item[1],))

    def _refused_lately(self, site: str) -> bool:
        row = self.db.execute("SELECT refused_on FROM sites WHERE site = ?", (site,)).fetchone()
        if row is None or row[0] is None:
            return False
        wait = timedelta(hours=Fetching().refused_wait_hours)
        return date.fromisoformat(self.today) - date.fromisoformat(row[0]) < wait

    def _next(self, site: str, backlog: bool = False) -> str | None:
        """The site's next page: never-opened before reopened, then by tier, score and age."""
        row = self.db.execute(
            "SELECT url FROM pages WHERE site = ? AND state = 'queued' AND (NOT ? OR opened_on IS NULL) "
            "ORDER BY opened_on IS NOT NULL, tier, score DESC, seq LIMIT 1",
            (site, backlog),
        ).fetchone()
        return None if row is None else str(row[0])

    def crawl(self, run: ds.PageRun, fetch: ds.FetchPage, group: str, *, backlog: bool = False) -> int:
        """Open this group's queued pages until the job's pages or time are used, or nothing is queued. Each
        site gets a share in proportion to its cap, so their waits overlap, a large site reaches its cap and
        can't crowd out the rest. Pages any job opened today count against a site's cap. The pages opened."""
        self._tidy()
        # Pages opened today, by any job: kept apart from the pages, so no tidy, requeue or restart lowers it.
        taken: Counter[str] = Counter(
            dict(self.db.execute("SELECT site, opened FROM counted WHERE day = ?", (self.today,)).fetchall())
        )
        self.db.execute("INSERT OR IGNORE INTO part_group(name) VALUES (?)", (group,))
        self.db.commit()
        sites = [s for s in self.sites.values() if s.group == group and not self._refused_lately(s.name)]
        # What an earlier third or turn of this run opened (this job's part says) counts against its pages.
        earlier = self.db.execute("SELECT opened FROM part_group WHERE name = ?", (group,)).fetchone()[0]
        opened = 0
        while earlier + opened < self.settings.max_pages_per_run and run.clock() < run.stop_at:
            self._due(run, run.paced.sleep, idle=False)
            turn = self._turn(run, sites, taken, backlog)
            if turn is None and self.later:
                self._due(run, run.paced.sleep, idle=True)
                turn = self._turn(run, sites, taken, backlog)
            if turn is None:
                break
            site, url = turn
            opened += 1
            self._count(site.name, taken, 1)
            self.db.execute("UPDATE part_group SET opened = ? WHERE name = ?", (earlier + opened, group))
            self.db.commit()  # counted before it is asked for: a job killed mid-load doesn't forget it
            if not self._open(run, fetch, site, url):  # not kept, in a replay: it takes no one's turn
                opened -= 1
                self._count(site.name, taken, -1)
                self.db.execute("UPDATE part_group SET opened = ? WHERE name = ?", (earlier + opened, group))
        # Still waiting when the run ended: the next run asks again.
        self.db.execute(
            "UPDATE pages SET state = 'unreachable', opened_on = ? WHERE state = 'waiting'", (self.today,)
        )
        self.later.clear()
        self.db.commit()
        return opened

    def refresh(self, sitemaps: Path | None) -> None:
        """Queue again what this run's start pages, sitemaps and recheck days ask for, after parts are taken in."""
        for site in list(self.sites.values()):
            self._seed(site, sitemaps)
        self._reopen()
        self.db.commit()

    def merge(self, part: Path) -> None:
        """Take in one crawl job's part: every link and newly queued page it found, and how far its own group's
        sites got. A part that never arrives leaves those sites as they were and costs nothing else."""
        try:
            self.db.execute("ATTACH DATABASE ? AS part", (str(part),))
            self._take()
        except sqlite3.DatabaseError:  # one damaged part costs only itself
            self.db.rollback()
            print("::warning::A crawl job's part can't be read; it is kept aside.", file=sys.stderr)
            digest = hashlib.sha256(part.read_bytes()).hexdigest()[:12]
            kept = self.path.parent.parent / "damaged" / f"{digest}.sqlite"
            kept.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(part, kept)
        if any(name == "part" for _, name, _ in self.db.execute("PRAGMA database_list")):
            self.db.execute("DETACH DATABASE part")

    def _take(self) -> None:
        groups = {g for (g,) in self.db.execute("SELECT name FROM part.part_group")}
        own = [s.name for s in self.sites.values() if s.group in groups]
        for everything in _TAKE_ALL:
            self.db.execute(everything)
        for name in own:
            for theirs in _TAKE_SITE:
                self.db.execute(theirs, (name,))
        self.db.commit()

    def _turn(
        self, run: ds.PageRun, sites: list[Site], taken: Counter[str], backlog: bool
    ) -> tuple[Site, str] | None:
        """The site furthest behind its share that has a page waiting, and that page."""
        waiting = [s for s in sites if taken[s.name] < s.cap and not s.reads() & run.stopped]
        for site in sorted(waiting, key=lambda s: (taken[s.name] + 1) / s.cap):
            if (url := self._next(site.name, backlog)) is not None:
                return site, url
        return None

    def _open(self, run: ds.PageRun, fetch: ds.FetchPage, site: Site, url: str) -> bool:
        """Open one page; False when a replay has no kept copy of it."""
        if self.only is not None and not self.only(url):
            self.db.execute("UPDATE pages SET state = 'not saved' WHERE url = ?", (url,))
            return False
        body = None
        if run.may_open(url):
            body = run.load(url, url, lambda ask, _: fetch(ask, site.hosts))
        if body is not None and lf.is_file(body):  # an address with no extension that is a file
            self.db.execute("UPDATE links SET kind = 'file' WHERE url = ?", (url,))
            self.db.execute(
                "UPDATE pages SET state = 'file', opened_on = ?, reason = NULL WHERE url = ?",
                (self.today, url),
            )
            self.db.commit()
        elif body is not None:
            try:
                final = lf.clean_address(getattr(body, "final_url", url)) or url
                run.found.extend(ds.dashboards_on(body, final, run.config))
                run.saved()  # its dashboards are on disk before the inventory marks it opened
                self.read(url, body, final=final)
            except Exception as e:  # a page too large to read is recorded; the run continues
                run.fail(url, e)
                body = None
        if (
            body is None and run.last_code == "host_stopped"
        ):  # another job's refusal: the page keeps its place
            run.stopped.add(run.last_host)
            return True
        if body is None:
            self._not_opened(run, site, url)
            return True
        run.done(url)
        return True

    def _passing(self, run: ds.PageRun) -> bool:
        """A server error, a timeout or a dropped connection says nothing about the page: never a month's rest. A
        refusal of ours that will not change (``final``: a workbook, several downloads) is not one."""
        if run.last_final:
            return False
        server = run.last_code == "http_error" and (run.last_status or 0) >= 500
        return server or run.last_code in ("timeout", "connect_failed")

    def _try_again(self, run: ds.PageRun, url: str) -> None:
        """Wait and ask again in this run, else leave it for the next."""
        self.tries[url] += 1
        again = self.tries[url] <= RETRIES
        if again:
            self.later.append((run.clock() + RETRY_WAIT_S * self.tries[url], url))
        self.db.execute(
            "UPDATE pages SET state = ?, opened_on = ?, reason = ? WHERE url = ?",
            (
                "waiting" if again else "unreachable",
                None if again else self.today,
                run.failures[-1].reason,
                url,
            ),
        )
        self.db.commit()

    def _not_opened(self, run: ds.PageRun, site: Site, url: str) -> None:
        if self._passing(run):
            self._try_again(run, url)
            return
        closed = run.last_code == "robots_disallowed"
        reason = "closed by robots.txt" if closed else run.failures[-1].reason
        if run.last_code == "redirect_refused" and url in site.start and "never opens" not in reason:
            reason = f"{ELSEWHERE}: {reason}"
            self.db.execute("INSERT OR REPLACE INTO elsewhere VALUES (?, ?)", (site.name, site.fingerprint()))
        self.db.execute(
            "UPDATE pages SET state = ?, opened_on = ?, reason = ? WHERE url = ?",
            (
                "closed by robots.txt" if closed else "failed",
                self.today,
                reason,
                url,
            ),
        )
        if site.reads() & run.stopped:  # a refusal, the site's own or its vendor's: the site waits
            self.db.execute(
                "INSERT INTO sites(site, refused_on) VALUES (?, ?) ON CONFLICT(site) DO UPDATE SET "
                "refused_on = excluded.refused_on",
                (site.name, self.today),
            )
        self.db.commit()

    # ------------------------------------------------------------------------------------------------- coverage

    def coverage(self) -> dict[str, object]:
        """Per site: pages known, opened, left, failed, set aside, whether it refused, and links by kind."""
        sites: dict[str, object] = {}
        never = 0
        for name in sorted(self.sites):
            states = dict(
                self.db.execute(
                    "SELECT state, COUNT(*) FROM pages WHERE site = ? GROUP BY state", (name,)
                ).fetchall()
            )
            fresh = self.db.execute(
                "SELECT COUNT(*) FROM pages WHERE site = ? AND state = 'queued' AND opened_on IS NULL",
                (name,),
            ).fetchone()[0]
            refused = self._refused_lately(name)
            never += 0 if refused else fresh
            elsewhere = self.db.execute(
                "SELECT COUNT(*) FROM pages WHERE site = ? AND instr(reason, ?) = 1", (name, ELSEWHERE)
            ).fetchone()[0]
            kinds = self.db.execute(
                "SELECT l.kind, COUNT(DISTINCT l.url) FROM links l JOIN seen s ON s.url = l.url JOIN pages p "
                "ON p.url = s.page_url WHERE p.site = ? GROUP BY l.kind",
                (name,),
            ).fetchall()
            sites[name] = {
                "known": sum(states.values()), "opened": states.get("opened", 0), "left": states.get("queued", 0),
                "failed": states.get("failed", 0) + states.get("unreachable", 0),
                "files": states.get("file", 0), "set_aside": states.get("set aside", 0), "refused": refused,
                "closed_by_robots": states.get("closed by robots.txt", 0), "start_elsewhere": bool(elsewhere),
                "links": dict(kinds),
            }  # fmt: skip
        patterns = self.db.execute(
            "SELECT pattern, set_aside FROM patterns WHERE set_aside > 0 ORDER BY set_aside DESC"
        ).fetchall()
        return {
            "day": self.today, "never_opened": never, "sites": sites, "patterns_set_aside": patterns,
            "hosts_for_a_person": [h for (h,) in self.db.execute("SELECT host FROM for_person ORDER BY host")],
        }  # fmt: skip

    def not_opened(self) -> Counter[str]:
        """The sites no page of which could be opened, counted by why. The reasons are fixed words: no site is
        named. A site not asked yet isn't counted."""
        why: Counter[str] = Counter()
        # A configured site with no host this job may open was left out altogether.
        if left_out := sum(s.host not in self.sites for s in self.settings.sites):
            why["not a government host"] = left_out
        for name in self.sites:
            rows = self.db.execute(
                "SELECT state, COALESCE(reason, '') FROM pages WHERE site = ?", (name,)
            ).fetchall()
            states = {state for state, _ in rows}
            if states & {"opened", "file"}:
                continue
            if self._refused_lately(name):
                why["refused us"] += 1
            elif "closed by robots.txt" in states:
                why["closed by robots.txt"] += 1
            elif any(reason.startswith(ELSEWHERE) for _, reason in rows):
                why["start page on another host"] += 1
            elif "unreachable" in states:
                why["no answer or a server error"] += 1
            elif "failed" in states:
                why["start page failed to load"] += 1
        return why

    def write_coverage(self, out: Path) -> None:
        ds.write_text(out / lf.COVERAGE, json.dumps(self.coverage(), indent=1) + "\n")

    def link_count(self) -> int:
        return int(self.db.execute("SELECT COUNT(*) FROM links").fetchone()[0])

    def close(self) -> None:
        self.db.commit()
        self.db.close()
