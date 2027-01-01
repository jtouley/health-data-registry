"""Links and their scores (#1293).

With the private settings file ``link_finder.yaml``, the dashboard scan records every link on every page it opens,
and goes on through each site the file names (site_crawl.py). Without the file the scan does what it did before.
This module reads the settings, takes the links off a page, and scores them: rules first, then the automated
screen (discovery.py's client). Nothing printed here names an address: the log is public.
"""

from __future__ import annotations

import csv
import hashlib
import hmac
import io
import json
import os
import re
import sqlite3
import sys
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, fields
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final
from urllib.parse import parse_qsl, unquote, urlencode, urljoin, urlsplit, urlunsplit

import yaml
from pydantic import Field, field_validator, model_validator

from health_data_registry import dashboard_scan as ds
from health_data_registry import discovery, fetch, private_settings
from health_data_registry.access import ScopeRefused, normalise, redact_url
from health_data_registry.adapters.html import Element, parse_html
from health_data_registry.registry import is_government_host, load_registry, load_yaml
from health_data_registry.source_config import Strict

LINKS_DIR: Final = Path("links")
INVENTORY: Final = LINKS_DIR / "latest" / "inventory.sqlite"
COVERAGE: Final = LINKS_DIR / "latest" / "coverage.json"
FILE_LINKS_CSV: Final = LINKS_DIR / "latest" / "file_links.csv"
MAX_GROUPS: Final = 6  # crawl jobs that run side by side
# The question a new site joins on; asked only when the settings word it.
SITE_QUESTION: Final = "michigan_health"
# Query parameters that say who is reading or where they came from, never which file is meant.
_TRACKING: Final = re.compile(
    r"(utm_.*|gclid|dclid|fbclid|msclkid|mc_cid|mc_eid|_ga|_gl|session_?id|jsessionid|phpsessid|aspsessionid.*"
    r"|cfid|cftoken)",
    re.I,
)
_PATH_SESSION: Final = re.compile(r";jsessionid=[^/]*", re.I)
_EXTENSIONS: Final = {
    ".csv": "csv", ".tsv": "csv", ".xlsx": "spreadsheet", ".xls": "spreadsheet", ".xlsm": "spreadsheet",
    ".pdf": "pdf", ".zip": "archive", ".json": "data_service", ".geojson": "data_service", ".doc": "document",
    ".docx": "document", ".ppt": "document", ".pptx": "document", ".png": "image", ".jpg": "image",
    ".jpeg": "image", ".gif": "image", ".svg": "image", ".mp4": "image", ".js": "asset", ".css": "asset",
    ".woff": "asset", ".woff2": "asset", ".ttf": "asset", ".eot": "asset", ".ico": "asset",
}  # fmt: skip
_DATA_PATHS: Final = ("/rest/services/", "/resource/", "/api/")
_HEADINGS: Final = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
TEXT_CHARS: Final = 300
SCORED_CSV: Final = LINKS_DIR / "latest" / "scored.csv"
KNOWN_CSV: Final = LINKS_DIR / "latest" / "known.csv"
_FACTS_VERSION: Final = 1  # raise it when what is sent about a link changes


# The question the cut-off reads; the settings word it, but it is always asked and always yes or no.
SCORE: Final = "holds_data"


class Screen(Strict):
    """The screen block: the model and questions, and the run's limits."""

    url: str
    model: str = Field(min_length=1)
    links_per_request: int = Field(ge=1, le=50)
    max_per_run: int = Field(ge=0, le=20_000)
    max_retries: int = Field(ge=0, le=20)
    max_wait_seconds: int = Field(ge=1, le=3600)
    max_run_minutes: int = Field(ge=1, le=discovery.MAX_RUN_MINUTES)
    questions: dict[str, dict[str, Any]]

    @field_validator("url")
    @classmethod
    def _pinned_host(cls, v: str) -> str:
        return discovery.screen_url(v)

    @field_validator("questions")
    @classmethod
    def _asked(cls, v: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        for name, raw in v.items():
            discovery.parse_question(name, raw)
        if v.get(SCORE, {}).get("type") != "noul":
            raise ValueError(f"questions must include {SCORE} as a yes-or-no question")
        return v

    def parsed(self) -> list[discovery.Question]:
        return [discovery.parse_question(k, v) for k, v in self.questions.items()]

    @property
    def version(self) -> str:
        """A fingerprint of what shapes an answer (url, model, questions): another one is asked again."""
        block = [self.url, self.model, self.questions, _FACTS_VERSION]
        return hashlib.sha256(json.dumps(block, sort_keys=True).encode()).hexdigest()[:12]


class Trial(Strict):
    """The trial pull: which scored links are fetched, how many a run, and the largest file kept."""

    cutoff: float = Field(gt=0, le=1)
    max_per_run: int = Field(ge=0, le=50)
    max_bytes: int = Field(ge=1_000, le=50_000_000)


# A host and a folder on it, such as "cms.vendor.example/sites/county/": no port, escape, query or "..".
_FOLDER: Final = re.compile(r"([a-z0-9-]+(?:\.[a-z0-9-]+)+)(/(?:[A-Za-z0-9_~-][A-Za-z0-9._~-]*/)+)")


@dataclass(frozen=True)
class Folder:
    """The folder a government site owns on its website vendor's host: all that may be opened there."""

    host: str
    prefix: str

    @classmethod
    def parse(cls, value: str) -> Folder:
        found = _FOLDER.fullmatch(value)
        # The last label holds a letter: an IP address, however it is written, is no vendor's name.
        if (
            found is None
            or found[1].rsplit(".", 1)[1].isdigit()
            or found[1].rsplit(".", 1)[1].startswith("0x")
        ):
            raise ValueError("a vendor folder is a host and a folder on it, ending in a slash")
        return cls(found[1], found[2])

    def holds(self, url: str) -> bool:
        parts = urlsplit(url)
        path = parts.path
        while (decoded := unquote(path)) != path:  # as a server that decodes twice would read it
            path = decoded
        # No slash that was written encoded, and no "..", with or without path parameters ("..;").
        if "\\" in path or path.count("/") != parts.path.count("/"):
            return False
        return (
            parts.scheme == "https"
            and parts.netloc.lower().removesuffix(":443") == self.host
            and path.startswith(self.prefix)
            and all(segment.split(";")[0] != ".." for segment in path.split("/"))
        )


class SiteSettings(Strict):
    """One site to go through: its host, other names it answers under, the pages to start from, the sitemap copy
    that lists its pages (a name in dashboard_scan.yaml), its health sections, its pages a run, and the folder on
    its website vendor's host where its files live, when they do."""

    host: str
    aliases: list[str] = Field(default_factory=list)
    start: list[str] = Field(min_length=1)
    sitemap: str | None = None
    health: list[str] = Field(default_factory=list)
    cap: int = Field(ge=1, le=500)
    group: str = "main"  # the sites one crawl job reads; a site is in exactly one
    vendor_folder: str | None = None  # "host/folder/": opened for this site only

    @field_validator("vendor_folder")
    @classmethod
    def _a_folder(cls, v: str | None) -> str | None:
        if v is not None and is_government_host(Folder.parse(v).host):
            raise ValueError("a government host needs no vendor folder: name it in aliases")
        return v


def variants(host: str) -> set[str]:
    """A host with and without ``www.``: one site, read by one job."""
    return {host, host.removeprefix("www.") if host.startswith("www.") else f"www.{host}"}


class Join(Strict):
    """When a site seen for the first time joins: the screen's answer to michigan_health at or above ``score``,
    linked from a health page, on a government host ending in one of ``suffixes``; other hosts are listed for a
    person."""

    score: float = Field(gt=0, le=1)
    max_new_per_run: int = Field(ge=0, le=20)
    cap: int = Field(ge=1, le=500)
    suffixes: list[str] = Field(min_length=1)
    never: list[str] = Field(min_length=1)  # hosts ending so never join (federal, other states): no default
    max_joined: int = Field(ge=1, le=200)  # sites joined in all
    group: str = "main"  # the crawl job group joined sites go to


class Settings(Strict):
    """``link_finder.yaml``."""

    version: int
    # A link on more than this share of the pages read is site navigation, once this many pages are read.
    nav_page_share: float = Field(gt=0, le=1)
    nav_min_pages: int = Field(ge=2)
    skip_link_hosts: list[str]  # social and other sites that never hold the data
    sites: list[SiteSettings] = Field(min_length=1)
    max_pages_per_run: int = Field(ge=1, le=3000)  # over every site
    recheck_days: int = Field(ge=1)  # when a page with no date from its publisher is opened again
    query_cap: int = Field(ge=1, le=10_000)  # pages of one address pattern with a query
    number_cap: int = Field(ge=1, le=100_000)  # pages of one address pattern with numbers in it
    health_words: list[str]  # in an address or link text: open these first
    last_words: list[str]  # news and press releases: open these last
    first_words: list[str] = Field(default_factory=list)  # publications and reports: open these first
    join: Join | None = None
    # The group whose hosts other scheduled jobs also read: it crawls in publisher-reads, in turn with them.
    shared_group: str = "shared"
    screen: Screen
    trial: Trial
    # The website vendors' domains a site's vendor_folder may be on: its host is one of these or under one.
    vendor_domains: list[str] = Field(default_factory=list)
    # Addresses of reports found by hand: each run says how many the links hold and how they score.
    known_links: list[str] = Field(default_factory=list)

    def groups(self) -> list[str]:
        """The other crawl groups, in a fixed order: each runs as its own job, numbered from 1."""
        named = {s.group for s in self.sites} | ({self.join.group} if self.join is not None else set())
        return sorted(named - {self.shared_group})

    @model_validator(mode="after")
    def _few_groups(self) -> Settings:
        if len(self.groups()) > MAX_GROUPS:
            raise ValueError(f"at most {MAX_GROUPS} crawl groups beside the shared one")
        return self

    @field_validator("vendor_domains")
    @classmethod
    def _whole_domains(cls, v: list[str]) -> list[str]:
        if not all(re.fullmatch(r"([a-z0-9-]+\.)+[a-z][a-z0-9-]+", domain) for domain in v):
            raise ValueError("vendor_domains are domain names of two labels or more")
        return v

    @model_validator(mode="after")
    def _folders_on_vendors(self) -> Settings:
        hosts = [Folder.parse(s.vendor_folder).host for s in self.sites if s.vendor_folder]
        if not all(any(h == d or h.endswith("." + d) for d in self.vendor_domains) for h in hosts):
            raise ValueError("a vendor folder's host must be under one of vendor_domains")
        return self

    @model_validator(mode="after")
    def _one_group_a_host(self) -> Settings:
        group: dict[str, str] = {}
        for site in self.sites:
            vendor = (Folder.parse(site.vendor_folder).host,) if site.vendor_folder else ()
            for host in (site.host, *site.aliases, *vendor):
                if any(group.setdefault(h, site.group) != site.group for h in variants(host)):
                    raise ValueError("a host is in two crawl groups: one reader per host")
        return self

    @model_validator(mode="after")
    def _join_is_asked(self) -> Settings:
        if self.join is not None and self.screen.questions.get(SITE_QUESTION, {}).get("type") != "noul":
            raise ValueError(f"join needs {SITE_QUESTION} as a yes-or-no question")
        return self


def load_settings(folder: Path) -> Settings | None:
    """The link settings in ``folder``, or None when there are none (the scan then records no link). A file that
    can't be used stops the run; no message quotes it."""
    if not (folder / private_settings.LINK_FINDER).is_file():
        return None
    source = private_settings.read(private_settings.LINK_FINDER, folder=folder)
    try:
        return Settings.model_validate(load_yaml(source.text))
    except (ValueError, TypeError, yaml.YAMLError) as e:
        raise ds.ScanError(f"{private_settings.LINK_FINDER} can't be used ({type(e).__name__}).") from None


Allow = Callable[[str], bool] | None


class VendorFolders:
    """The settings' vendor folders, each for its own site: what a load for that site may reach there."""

    def __init__(self, sites: Iterable[tuple[frozenset[str], Folder]] = ()) -> None:
        self._sites = list(sites)
        self.hosts = frozenset(folder.host for _, folder in self._sites)

    @classmethod
    def of(cls, settings: Settings, skip: Iterable[str] = ()) -> VendorFolders:
        skipped = frozenset(skip)
        return cls(
            (frozenset(h for x in (s.host, *s.aliases) for h in variants(x)), folder)
            for s in settings.sites
            if s.vendor_folder and (folder := Folder.parse(s.vendor_folder)).host not in skipped
        )

    def holds(self, url: str) -> bool:
        return any(folder.holds(url) for _, folder in self._sites)

    def _folder_for(self, url: str) -> Folder | None:
        """The folder of the site ``url`` belongs to; for a vendor host's robots.txt, any folder on that host."""
        parts = urlsplit(url)
        host = parts.hostname or ""
        for hosts, folder in self._sites:
            if host in hosts or folder.holds(url):
                return folder
        if parts.path == "/robots.txt":
            return next((f for _, f in self._sites if f.host == host), None)
        return None

    def clock(self, url: str) -> str:
        """The address the pace is counted on: a site with a vendor folder and the vendor's host share one, so
        the vendor is never asked sooner because a site's address led there."""
        folder = self._folder_for(url)
        return url if folder is None else f"https://{folder.host}/"

    def reads(self, url: str) -> frozenset[str]:
        """The hosts a load of ``url`` may ask: its own, and its site's vendor host."""
        folder = self._folder_for(url)
        return frozenset({urlsplit(url).hostname or ""} | ({folder.host} if folder else set()))

    def narrow(self, url: str, hosts: frozenset[str], allow: Allow) -> tuple[frozenset[str], Allow, Allow]:
        """``hosts``, ``allow`` and ``within`` (browser_fetch) for one load of ``url``: of the vendor hosts, only
        the one of the site ``url`` belongs to, and on it only that site's folder and robots.txt. robots.txt
        (``allow``) still decides inside the folder."""
        if not self.hosts:
            return hosts, allow, None
        mine = self._folder_for(url)
        hosts = (hosts - self.hosts) | ({mine.host} if mine else frozenset())
        # Read now: a robots.txt asked for inside a load would start a browser within one.
        if allow is not None and mine is not None and mine.host != urlsplit(url).hostname:
            allow(f"https://{mine.host}/")

        def permits(address: str) -> bool:
            parts = urlsplit(address)
            if (parts.hostname or "") not in self.hosts:
                return True
            return mine is not None and (
                mine.holds(address) or (parts.hostname == mine.host and parts.path == "/robots.txt")
            )

        def gate(address: str) -> bool:
            return permits(address) and (allow is None or allow(address))

        return hosts, gate, permits


def clean_address(href: str, base: str | None = None) -> str | None:
    """The link ``href`` names, normalised (access.normalise), with no key, session or tracking parameter; None
    when it isn't an https link."""
    try:
        url = normalise(href, base)
    except (ScopeRefused, ValueError):
        return None
    parts = urlsplit(redact_url(url))
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    kept = [(k, v) for k, v in pairs if not _TRACKING.fullmatch(k)]
    query = parts.query if len(kept) == len(pairs) else urlencode(kept)
    path = _PATH_SESSION.sub("", parts.path)
    return urlunsplit((parts.scheme, parts.netloc, path, query, ""))


def kind_of(url: str, scan: ds.Config) -> str:
    """csv, spreadsheet, pdf, archive, data_service, document, image, dashboard or page, by host and extension."""
    if ds.platform_of(url, scan) is not None:
        return "dashboard"
    path = urlsplit(url).path.lower()
    if (kind := _EXTENSIONS.get(Path(path).suffix)) is not None:
        return kind
    return "data_service" if any(p in path for p in _DATA_PATHS) else "page"


@dataclass(frozen=True)
class Link:
    page_url: str
    page_title: str
    heading: str
    text: str
    url: str
    kind: str
    first_seen: str = ""


_EMBEDDED: Final = re.compile(
    r"""["'](https?:(?:\\?/){2}[^"'\s<>]+|/[^"'\s<>]*\.(?:pdf|csv|xlsx?|zip|json))["']"""
)


# Addresses no person clicks through to a page of data, so a crawl never asks for one: plugin folders, machine
# interfaces, feeds and image stores. A limit that protects publishers, so it stays in code.
_NEVER_OPEN: Final = re.compile(
    r"/wp-content/plugins/|/xmlrpc\.php|/wp-json\b|/feed/?($|\?)|[?&]feed=|\.(rss|atom|xml)($|\?)"
    r"|/(linkimages|pdfimages|imagerepository)/",
    re.I,
)
# A platform's own programming interface (Wix's hands out access tokens here): never opened, never kept.
_NEVER_KEEP: Final = "/_api/"
_COUNT_KEY: Final = os.urandom(16)


def _as_served(url: str) -> str:
    """The address as its server reads it: percent escapes decoded once, so %5Fapi is _api."""
    return unquote(url).lower()


def openable(url: str) -> bool:
    served = _as_served(url)
    return _NEVER_OPEN.search(served) is None and _NEVER_KEEP not in served


def bare(url: str) -> str:
    """The address with its host's ``www.`` taken off: the two name one page."""
    return url.replace("://www.", "://", 1)


# The first bytes of a PDF, a zip-based or older Office file, and an image: an address that turned out to be a file.
_FILE_STARTS: Final = (b"%PDF", b"PK\x03\x04", b"\xd0\xcf\x11\xe0", b"\x89PNG", b"\xff\xd8\xff", b"GIF8")


def is_file(body: bytes) -> bool:
    return body.startswith(_FILE_STARTS)


def _address(raw: str, page_url: str) -> tuple[str, str] | None:
    """(address, kind when it isn't decided by the address) for any link a page holds; None for a fragment, a
    script or inline data."""
    lowered = raw.lower()
    if not raw or lowered.startswith(("#", "javascript:", "data:", "blob:")):
        return None
    if lowered.startswith(("mailto:", "tel:")):
        # Counted, never kept: an address or number is a person's, and leads to no data.
        kind = "mail" if lowered.startswith("m") else "phone"
        # Keyed with a value made for this process only, so no address can be confirmed by guessing it.
        return f"{kind}:{hmac.new(_COUNT_KEY, raw.encode(), 'sha256').hexdigest()[:12]}", kind
    try:
        absolute = urljoin(page_url, raw)
    except ValueError:  # kept as a count (coverage's links by kind), never the text itself
        return f"unreadable:{hashlib.sha256(raw.encode()).hexdigest()[:12]}", "unreadable"
    if _NEVER_KEEP in _as_served(absolute):
        return None
    if absolute.lower().startswith("http://"):  # recorded, never fetched
        return redact_url(absolute), ""
    clean = clean_address(absolute)
    # Asked of the cleaned address too: an escaped one (%5Fapi) reads as itself only then.
    return None if clean is None or _NEVER_KEEP in _as_served(clean) else (clean, "")


def _raw_links(el: Element) -> Iterable[str]:
    """Every address an element holds: href, src, a data attribute that looks like one, and addresses written
    into a script (embedded page data, "load more" lists)."""
    if el.tag == "script":
        text = "".join(c for c in el.children if isinstance(c, str))
        yield from (m.group(1).replace("\\/", "/") for m in _EMBEDDED.finditer(text))
    for name, value in el.attrs.items():
        data = name.startswith("data-") and value.startswith(("https://", "http://", "/"))
        if name.startswith("data-") and name.endswith("srcset"):  # pictures: each an address and its width
            yield from (part.split()[0] for part in value.split(",") if part.split())
        elif (name in ("href", "src") and el.tag != "base") or data:
            yield value.strip()


def _base(root: Element, page_url: str) -> str:
    """What the page's relative addresses are read against: its ``<base href>``, else its own address."""
    href = next((el.attrs["href"] for el in root.iter() if el.tag == "base" and el.attrs.get("href")), "")
    try:
        return urljoin(page_url, href.strip())
    except ValueError:
        return page_url


def clicked(html: bytes | str, page_url: str) -> frozenset[str]:
    """The addresses a person can click on the page: its links, not what it loads or names in a script."""
    root = parse_html(html)
    base = _base(root, page_url)
    hrefs = (el.attrs.get("href", "").strip() for el in root.iter() if el.tag in ("a", "area"))
    return frozenset(found[0] for found in (_address(h, base) for h in hrefs) if found is not None)


def _text_of(el: Element) -> str:
    own = el.text() if el.tag in ("a", "button", "li", "option") else ""
    return own or el.attrs.get("title") or el.attrs.get("aria-label") or el.attrs.get("alt") or ""


def links_on(html: bytes | str, page_url: str, scan: ds.Config, today: str = "") -> list[Link]:
    """Every link on the page, each address once, with its text and the nearest heading above it."""
    title = ds.page_title(html)[:TEXT_CHARS]
    found: dict[str, Link] = {}
    heading = ""
    root = parse_html(html)
    base = _base(root, page_url)
    for el in root.iter():
        if el.tag in _HEADINGS:
            heading = el.text()[:TEXT_CHARS]
        for url, kind in filter(None, (_address(raw, base) for raw in _raw_links(el))):
            text = "" if kind in ("mail", "phone") else _text_of(el)[:TEXT_CHARS]
            if url not in found or (not found[url].text and text):
                found[url] = Link(page_url, title, heading, text, url, kind or kind_of(url, scan), today)
    return list(found.values())


# A spreadsheet runs a cell that starts like a formula, and these files hold publishers' own words.
def write_csv(path: Path, columns: Sequence[str], rows: Iterable[Mapping[str, Any]]) -> None:
    text = io.StringIO()
    writer = csv.DictWriter(text, fieldnames=list(columns), extrasaction="ignore", lineterminator="\n")
    writer.writeheader()
    for row in rows:
        writer.writerow({k: discovery.cell(v) for k, v in row.items()})
    ds.write_text(path, text.getvalue())


def _link(row: Mapping[str, str]) -> Link:
    """A recorded or scored row as a Link; a field the row lacks is empty."""
    return Link(**{f.name: row.get(f.name, "") for f in fields(Link)})


# ------------------------------------------------------------------------------------------------- the score


def catalogued(registry: Iterable[Any]) -> dict[str, str]:
    """Each address a catalog entry already holds, with the entry's title. Exact addresses only: a source's
    landing page doesn't make every page under it held."""
    out: dict[str, str] = {}
    for dataset in registry:
        entry = dataset.entry
        for url in (entry.source.api_url, entry.source.landing_url, entry.codebook_url):
            if (clean := clean_address(url)) is not None:
                out.setdefault(clean, entry.title)
    return out


def rule_for(
    link: Link,
    on_pages: int,
    pages: int,
    settings: Settings,
    held: Mapping[str, str],
    files: frozenset[str] = frozenset(),
) -> str:
    """Why a link is not data, decided without the screen; empty when the screen is asked."""
    host = urlsplit(link.url).hostname or ""
    if link.page_url in files and not link.page_title:
        return "found inside a file: not sent to the screen"
    if link.url in held:
        return "already in the catalog"
    if link.kind in ("mail", "phone") or any(
        host == h or host.endswith("." + h) for h in settings.skip_link_hosts
    ):
        return "mail or social link"
    if not link.url.startswith("https://"):
        return "not an https link"
    if link.url == clean_address(link.page_url) or link.kind in ("image", "asset"):
        return "not a data file or page"
    if pages >= settings.nav_min_pages and on_pages / pages > settings.nav_page_share:
        return "site navigation"
    return ""


def _facts(number: int, link: Link) -> str:
    """The public facts about one link, all that is sent: its text, heading, page title and address."""
    return (
        f"Link {number}\nText: {link.text}\nHeading above it: {link.heading}\n"
        f"Page title: {link.page_title}\nAddress: {link.url}"
    )


def request_body(links: Sequence[Link], screen: Screen) -> bytes:
    """One request about several links: each question asked once per link, named ``link<n>_<question>``."""
    questions = {
        f"link{n}_{q.name}": q.as_api() | {"instructions": f"About link {n}: {q.instructions}"}
        for n in range(1, len(links) + 1)
        for q in screen.parsed()
    }
    text = "\n\n".join(_facts(n, link) for n, link in enumerate(links, 1))
    return json.dumps(
        {"model": screen.model, "input": text, "questions": questions}, ensure_ascii=False
    ).encode()


def batches(links: Sequence[Link], screen: Screen) -> Iterable[tuple[list[Link], bytes]]:
    """The links in requests of at most links_per_request that each fit one POST; a link too long to send alone
    comes with an empty body."""
    start = 0
    while start < len(links):
        size = screen.links_per_request
        while True:
            batch = list(links[start : start + size])
            body = request_body(batch, screen)
            if len(body) <= fetch.MAX_POST_BODY or len(batch) == 1:
                break
            size = len(batch) - 1
        yield batch, body if len(body) <= fetch.MAX_POST_BODY else b""
        start += len(batch)


def _answers_for(doc: object, number: int, screen: Screen) -> dict[str, Any]:
    answers = doc.get("answers") if isinstance(doc, Mapping) else None
    prefix = f"link{number}_"
    own = {
        k.removeprefix(prefix): v
        for k, v in (answers.items() if isinstance(answers, Mapping) else ())
        if k.startswith(prefix)
    }
    return discovery.parse_answers({"answers": own}, screen.parsed())


@dataclass
class Asked:
    """What one round of requests came to: answers by address, and why the rest have none."""

    answers: dict[str, dict[str, Any]] = field(default_factory=dict)
    notes: dict[str, str] = field(default_factory=dict)
    stopped: str | None = None
    tokens: int = 0


def ask(
    links: Sequence[Link],
    screen: Screen,
    key: str,
    *,
    post: discovery.Poster | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> Asked:
    """The screen's answers for these links, within the run's minutes (discovery's client, host pin and
    retries)."""
    out = Asked()
    deadline = clock() + screen.max_run_minutes * 60
    over = f"the run reached its {screen.max_run_minutes} minutes"
    how: dict[str, Any] = {"post": post, "sleep": sleep, "clock": clock, "deadline": deadline}
    for batch, body in batches(links, screen):
        if out.stopped is None and clock() > deadline:
            out.stopped = over
        if out.stopped is None:
            try:
                _ask_batch(out, batch, body, screen, key, over, how)
                continue
            except discovery.ScreenStopped as e:
                out.stopped = str(e)
            except discovery.ScreenError as e:
                out.notes.update({x.url: f"the screen gave no usable answer: {e}" for x in batch})
                continue
        out.notes.update({x.url: f"not screened yet ({out.stopped})" for x in batch})
    return out


def _ask_batch(
    out: Asked,
    batch: Sequence[Link],
    body: bytes,
    screen: Screen,
    key: str,
    over: str,
    how: Mapping[str, Any],
) -> None:
    if not body:
        raise discovery.ScreenError("its facts are too long to send")
    doc, tokens = discovery.ask_screen(
        screen.url, body, key, max_retries=screen.max_retries, max_wait_seconds=screen.max_wait_seconds,
        out_of_time=over, **how,
    )  # fmt: skip
    out.tokens += tokens
    for n, link in enumerate(batch, 1):
        try:
            out.answers[link.url] = _answers_for(doc, n, screen)
        except discovery.ScreenError as e:
            out.notes[link.url] = f"the screen gave no usable answer: {e}"


def recorded(folder: Path) -> tuple[dict[str, tuple[Link, int]], int]:
    """Each recorded link with the number of pages it is on, from the inventory; and the number of pages read."""
    path = folder / INVENTORY
    if not path.is_file():
        return {}, 0
    db = sqlite3.connect(path)
    try:
        rows = db.execute(
            "SELECT l.page_url, l.page_title, l.heading, l.text, l.url, l.kind, l.first_seen, "
            "(SELECT COUNT(*) FROM seen s WHERE s.url = l.url) FROM links l"
        ).fetchall()
        pages = db.execute("SELECT COUNT(DISTINCT page_url) FROM seen").fetchone()[0]
    finally:
        db.close()
    return {r[4]: (Link(*r[:7]), int(r[7])) for r in rows}, int(pages)


def scored_columns(screen: Screen) -> list[str]:
    """scored.csv's columns: the link, the rule that dropped it, each answer (a choice also its probability)."""
    answers = (
        c for q in screen.parsed() for c in ([q.name, f"{q.name}_p"] if q.type == "choice" else [q.name])
    )
    return [
        "url", "text", "heading", "page_title", "page_url", "pages", "kind", "rule", "for_a_person", *answers,
        "screened_at", "model", "screen_version", "screen_note",
    ]  # fmt: skip


def _for_a_person(link: Link, folders: VendorFolders) -> str:
    """A data file on a host this job doesn't open, such as a file vendor no site names: kept and marked."""
    files = ("csv", "spreadsheet", "pdf", "archive", "data_service")
    outside = not (is_government_host(urlsplit(link.url).hostname or "") or folders.holds(link.url))
    return "a file on another host" if link.kind in files and outside else ""


def _unanswered(
    rows: Mapping[str, dict[str, Any]],
    before: Mapping[str, Mapping[str, str]],
    screen: Screen,
    columns: Sequence[str],
) -> list[str]:
    """The addresses the screen still has to be asked about; an earlier answer of the same fingerprint is kept."""
    answered = columns[columns.index("for_a_person") + 1 :]
    out = []
    for url, row in rows.items():
        old = before.get(url, {})
        if row["rule"]:
            continue
        if old.get("screen_version") == screen.version and old.get(SCORE):
            row |= {c: old.get(c, "") for c in answered}
        else:
            out.append(url)
    return out


def score(
    previous: Path,
    out: Path,
    settings: Settings,
    key: str | None,
    registry: Iterable[Any],
    *,
    post: discovery.Poster | None = None,
    sleep: Callable[[float], None] = time.sleep,
    today: str = "",
) -> dict[str, int]:
    """Rules first, then the screen for what is left: ``links/latest/scored.csv``, and the run's counts."""
    screen = settings.screen
    held = catalogued(registry)
    links, pages = recorded(previous)
    files = frozenset(r["page_url"] for r in discovery.read_csv(previous / FILE_LINKS_CSV))
    before = {r["url"]: r for r in discovery.read_csv(previous / SCORED_CSV)}
    columns = scored_columns(screen)
    folders = VendorFolders.of(settings)
    rows = {
        url: asdict(link)
        | {"pages": on_pages, "for_a_person": _for_a_person(link, folders)}
        | {"rule": rule_for(link, on_pages, pages, settings, held, files)}
        for url, (link, on_pages) in sorted(links.items())
    }
    pending = sorted(
        (links[url][0] for url in _unanswered(rows, before, screen, columns)),
        key=lambda x: (x.kind == "page", x.url),  # files, data services and dashboards before pages
    )
    asked = ask(pending[: screen.max_per_run], screen, key, post=post, sleep=sleep) if key else Asked()
    stamp = {"screened_at": today, "model": screen.model, "screen_version": screen.version}
    for link in pending:
        url = link.url
        if url in asked.answers:
            rows[url] |= asked.answers[url] | stamp
        else:
            why = asked.notes.get(url) or ("this run's cap reached" if key else "no key for the screen")
            rows[url]["screen_note"] = why
    ranked = sorted(rows.values(), key=lambda r: (-as_score(r.get(SCORE)), str(r["url"])))
    write_csv(out / SCORED_CSV, columns, ranked)
    counts = _counts(rows.values(), asked) | {"to ask": len(pending)}
    return counts | _known(out, settings, rows)


# A query that only tells a cache which copy is wanted (?t=1700000000), not which file.
_STAMPS: Final = frozenset({"t", "v", "ver", "version", "ts", "cb", "_"})
_STAMP: Final = re.compile(r"[0-9a-f.\-]*", re.I)


def bare_host(host: str) -> str:
    return host.lower().removeprefix("www.")


def _same_file(url: str, aliases: Mapping[str, str]) -> tuple[str, str, tuple[tuple[str, str], ...]]:
    """What two addresses of one file share: the site under any declared name, the path and the real query."""
    parts = urlsplit(url)
    host = bare_host(parts.hostname or "")
    query = tuple(
        sorted(
            (k, v)
            for k, v in parse_qsl(parts.query, keep_blank_values=True)
            if not (k.lower() in _STAMPS and _STAMP.fullmatch(v))
        )
    )
    return aliases.get(host, host), parts.path, query


def _known(out: Path, settings: Settings, rows: Mapping[str, Mapping[str, Any]]) -> dict[str, int]:
    """How the reports found by hand fare: ``links/latest/known.csv``, and counts."""
    if not settings.known_links:
        return {}
    urls = [clean_address(url) or url for url in settings.known_links]
    aliases = {
        bare_host(other): bare_host(site.host)
        for site in settings.sites
        for other in (site.host, *site.aliases)
    }
    held = {_same_file(url, aliases): row for url, row in rows.items()}
    found = [held.get(_same_file(url, aliases), {}) for url in urls]
    write_csv(
        out / KNOWN_CSV,
        ("url", "found", SCORE, "rule"),
        (
            {"url": url, "found": "yes" if row else "no", SCORE: row.get(SCORE), "rule": row.get("rule")}
            for url, row in zip(urls, found, strict=True)
        ),
    )
    return {
        "known reports": len(urls),
        "known found": sum(1 for row in found if row),
        "known at or above the cutoff": sum(
            1 for row in found if as_score(row.get(SCORE)) >= settings.trial.cutoff
        ),
    }


def _counts(rows: Iterable[Mapping[str, Any]], asked: Asked) -> dict[str, int]:
    every = list(rows)
    wanted = [r for r in every if not r["rule"]]
    scored = sum(r.get(SCORE) not in (None, "") for r in wanted)
    return {
        "links": len(every),
        "by rule": len(every) - len(wanted),
        "screened": len(asked.answers),
        "kept": scored - len(asked.answers),
        "waiting": len(wanted) - scored,
        "tokens": asked.tokens,
        "key refused": int((asked.stopped or "").startswith(discovery.REFUSED_KEY)),
        "out of credit": int((asked.stopped or "").startswith(discovery.OUT_OF_CREDIT)),
    }


def as_score(value: object) -> float:
    """A stored score as a number; -1 when there is none."""
    try:
        return float(str(value))
    except ValueError:
        return -1.0


# ------------------------------------------------------------------------------- how often the score is right


def known_links(registry: Iterable[Any], negatives: Path, previous: Path | None) -> list[tuple[Link, bool]]:
    """Links whose answer is known: catalogued sources' own (True: they lead to data) and plain non-data ones
    (the file's). With a downloaded index (``previous``), the recorded text of each catalogued link is used, and
    the recorded navigation and social links count as non-data."""
    held = catalogued(registry)
    out: dict[str, tuple[Link, bool]] = {
        url: (Link("", title, "", title, url, "page"), True) for url, title in held.items()
    }
    for item in load_yaml(negatives.read_text(encoding="utf-8")):
        url = str(item["address"])
        out.setdefault(url, (Link("", "", str(item["heading"]), str(item["text"]), url, "page"), False))
    if previous is not None:
        out.update({url: (link, True) for url, (link, _) in recorded(previous)[0].items() if url in held})
        for row in discovery.read_csv(previous / SCORED_CSV):
            if row.get("rule") in ("site navigation", "mail or social link"):
                out.setdefault(row["url"], (_link(row), False))
    return list(out.values())


def bands(known: Sequence[tuple[Link, bool]], asked: Asked) -> list[tuple[str, int, int]]:
    """For each score band: how many known links scored in it, and how many of those really lead to data."""
    scored = [(asked.answers[x.url][SCORE], truth) for x, truth in known if x.url in asked.answers]
    out = []
    for n in range(5):
        inside = [truth for value, truth in scored if min(int(value * 5), 4) == n]
        out.append((f"{n / 5:.1f} to {(n + 1) / 5:.1f}", len(inside), sum(inside)))
    return out


# -------------------------------------------------------------------------------------------------- commands


def add_score_arguments(p: Any) -> None:
    p.add_argument("--settings", type=Path, required=True, help="folder holding the fetched link_finder.yaml")
    p.add_argument("--previous", type=Path, required=True, help="local copy of the private source index")
    p.add_argument("--out", type=Path, required=True, help="folder the source-index files are written to")


def add_check_arguments(p: Any) -> None:
    p.add_argument("--settings", type=Path, required=True, help="folder holding link_finder.yaml")
    p.add_argument("--previous", type=Path, help="local copy of the source index, for recorded link text")
    p.add_argument("--negatives", type=Path, help="links that hold no data (default: eval/plain_links.yaml)")


def _required(folder: Path) -> Settings:
    settings = load_settings(folder)
    if settings is None:
        raise ds.ScanError(f"there is no {private_settings.LINK_FINDER} in the settings folder")
    return settings


def score_command(root: Path, settings: Path, previous: Path, out: Path) -> int:
    """``link-score``: counts only are printed. 1 when the settings can't be used, the key was refused or the
    screen's account is out of credit."""
    with private_settings.quiet_logs():
        try:
            counts = score(
                previous, out, _required(settings), os.environ.get(discovery.KEY_ENV, "").strip() or None,
                load_registry(root), today=datetime.now(UTC).date().isoformat(),
            )  # fmt: skip
        except (ds.ScanError, private_settings.SettingsUnavailable) as e:
            print(f"::error::{e}", file=sys.stderr)
            return 1
        except Exception as e:  # its message could quote an address or a setting
            print(f"::error::the scoring stopped on {private_settings.where(e)}.", file=sys.stderr)
            return 1
    refused = counts.pop("key refused")
    broke = counts.pop("out of credit")
    print("; ".join(f"{k}: {v}" for k, v in counts.items()))
    if broke:
        print(
            f"::error::{discovery.OUT_OF_CREDIT}: nothing more was sent, and every link not scored waits for the "
            "next run.",
            file=sys.stderr,
        )
        return 1
    if refused:
        print(f"::error::{discovery.REFUSED_KEY}.", file=sys.stderr)
        return 1
    if counts["to ask"] and not counts["screened"]:
        print("::error::no link was scored: check the screen's key, model and questions.", file=sys.stderr)
        return 1
    return 0


def check_command(root: Path, settings: Path, previous: Path | None, negatives: Path | None) -> int:
    """``link-check``: score links whose answer is known and print how often each score band is right."""
    screen = _required(settings).screen
    key = os.environ.get(discovery.KEY_ENV, "").strip()
    if not key:
        print(f"Set {discovery.KEY_ENV} to the screen's key.", file=sys.stderr)
        return 1
    known = known_links(load_registry(root), negatives or root / "eval" / "plain_links.yaml", previous)
    known = sorted(known, key=lambda pair: not pair[1])[: screen.max_per_run]  # the run's cap holds here too
    asked = ask([link for link, _ in known], screen, key)
    print(f"{len(asked.answers)} of {len(known)} known links scored (screen {screen.version})")
    print("score band   links  lead to data")
    for band, links, data in bands(known, asked):
        print(f"{band}   {links:5}  {data:5}" + (f" ({data / links:.0%})" if links else ""))
    return 0 if asked.stopped is None else 1
