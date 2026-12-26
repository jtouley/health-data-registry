"""Every link on the health pages the dashboard scan opens (#1293).

The scan (dashboard_scan.py) already opens each health page. When the private settings file ``link_finder.yaml`` is
there, every https link on a page is also recorded: its address without session and tracking parameters, its
text, the nearest heading above it, the page and its kind. No extra request is made. A linked health page on the
same host that the sitemap copy doesn't list joins the scan's queue after the listed ones, inside the same page cap.
Without the file the scan does what it did before.

Records go to the private ops dataset (``links/latest/links.csv``). Nothing printed here names an address: the
log is public.
"""

from __future__ import annotations

import csv
import io
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any, Final
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import yaml

from health_data_registry import dashboard_scan as ds
from health_data_registry import discovery, private_settings
from health_data_registry.access import ScopeRefused, normalise, redact_url
from health_data_registry.adapters.html import parse_html
from health_data_registry.registry import load_yaml
from health_data_registry.source_config import Strict

LINKS_DIR: Final = Path("links")
LINKS_CSV: Final = LINKS_DIR / "latest" / "links.csv"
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
    ".jpeg": "image", ".gif": "image", ".svg": "image", ".mp4": "image",
}  # fmt: skip
_DATA_PATHS: Final = ("/rest/services/", "/resource/", "/api/")
_HEADINGS: Final = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
_LINK_ATTRS: Final = {"a": "href", "area": "href", "iframe": "src", "tableau-viz": "src"}
TEXT_CHARS: Final = 300


class Settings(Strict):
    """``link_finder.yaml``."""

    version: int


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


def links_on(html: bytes | str, page_url: str, scan: ds.Config, today: str = "") -> list[Link]:
    """Every https link on the page, each address once, with its text and the nearest heading above it."""
    title = ds.page_title(html)[:TEXT_CHARS]
    found: dict[str, Link] = {}
    heading = ""
    for el in parse_html(html).iter():
        if el.tag in _HEADINGS:
            heading = el.text()[:TEXT_CHARS]
        attr = _LINK_ATTRS.get(el.tag)
        raw = el.attrs.get(attr, "").strip() if attr else ""
        url = clean_address(raw, page_url) if raw and not raw.startswith("#") else None
        if url is None:
            continue
        text = el.text() or el.attrs.get("title") or el.attrs.get("aria-label") or el.attrs.get("alt") or ""
        link = Link(page_url, title, heading, text[:TEXT_CHARS], url, kind_of(url, scan), today)
        if url not in found or (not found[url].text and link.text):
            found[url] = link
    return list(found.values())


# A spreadsheet runs a cell that starts like a formula, and these files hold publishers' own words.
def write_csv(path: Path, columns: Sequence[str], rows: Iterable[Mapping[str, Any]]) -> None:
    text = io.StringIO()
    writer = csv.DictWriter(text, fieldnames=list(columns), extrasaction="ignore", lineterminator="\n")
    writer.writeheader()
    for row in rows:
        writer.writerow({k: discovery.cell(v) for k, v in row.items()})
    ds.write_text(path, text.getvalue())


def _as[Row](cls: type[Row], row: Mapping[str, str]) -> Row:
    return cls(**{f.name: row.get(f.name, "") for f in fields(cls)})  # type: ignore[arg-type]


class LinkLog:
    """The links of one scan run: what was on record, what each page read now holds, and the linked health pages
    that join the queue."""

    def __init__(self, scan: ds.Config, listed: Sequence[ds.ListedPage], previous: Path | None, today: str):
        self.scan, self.today = scan, today
        self.listed = list(listed)
        self.known = {clean_address(p.loc) for p in listed}
        self.pages: dict[str, list[Link]] = {}
        for row in discovery.read_csv(previous / LINKS_CSV) if previous is not None else []:
            link = _as(Link, row)
            self.pages.setdefault(link.page_url, []).append(link)
        self.queued: set[str] = set()

    def more(self, checkpoint: ds.Checkpoint, queue: Sequence[ds.ListedPage]) -> list[ds.ListedPage]:
        """What to open after the scan's own queue: listed pages read before links were recorded, then linked
        pages still waiting (the ones that failed last)."""
        self.queued = {p.loc for p in queue}
        unread = [
            p for p in self.listed if p.loc in checkpoint.scanned and p.loc not in checkpoint.links_read
        ]
        waiting = sorted(
            (u for u in checkpoint.linked if u not in checkpoint.links_read),
            key=lambda u: u in checkpoint.failed,
        )
        return self._queue([*unread, *(ds.ListedPage(u, None, "linked") for u in waiting)])

    def _queue(self, pages: Iterable[ds.ListedPage]) -> list[ds.ListedPage]:
        out = [p for p in pages if p.loc not in self.queued]
        self.queued.update(p.loc for p in out)
        return out

    def read(self, page: ds.ListedPage, body: bytes, checkpoint: ds.Checkpoint) -> list[ds.ListedPage]:
        """Record the page's links; the linked health pages on its host that the sitemaps don't list."""
        links = links_on(body, page.loc, self.scan, self.today)
        seen = {x.url: x.first_seen for x in self.pages.get(page.loc, ())}
        self.pages[page.loc] = [
            Link(**{**asdict(x), "first_seen": seen.get(x.url) or x.first_seen}) for x in links
        ]
        checkpoint.links_read[page.loc] = self.today
        host = urlsplit(page.loc).hostname
        new = [
            x.url
            for x in links
            if x.kind == "page"
            and x.url not in self.known
            and x.url not in checkpoint.scanned
            and urlsplit(x.url).hostname == host
            and not urlsplit(x.url).query  # a query is how a calendar or a search makes pages without end
            and ds.is_health_page(x.url, self.scan)
        ]
        for url in new:
            checkpoint.linked.setdefault(url, page.loc)
        return self._queue(ds.ListedPage(u, None, "linked") for u in new)

    def count(self) -> int:
        return sum(len(v) for v in self.pages.values())

    def write(self, out: Path) -> None:
        rows = (asdict(x) for page in sorted(self.pages) for x in self.pages[page])
        write_csv(out / LINKS_CSV, [f.name for f in fields(Link)], rows)
