"""Fetch a public page from a catalogued publisher host that answers only a real browser (Playwright Chromium).

Some government hosts (michigan.gov behind Akamai, Tableau Server dashboards that build their data session in
JavaScript) send nothing useful to a plain HTTPS client. This fetcher opens the page in headless Chromium with
these rules. They follow fetch.py's where a browser allows it; where it doesn't, the difference is stated here.

- The same honest user agent (``fetch.USER_AGENT``); nothing that hides that a program is reading the page: no
  user-agent spoofing, no stealth or fingerprint plugins, no proxies of our own (the operator's egress proxy,
  ``HDR_HTTPS_PROXY``, is used as fetch.py uses it), no sign-ins, no CAPTCHA solving.
- The same host allowlist, checked on every request the browser context makes (popups included): HTTPS to a
  catalogued host only; anything else is aborted, never followed. Images, fonts and media are not loaded (the
  data never needs them). Workbook downloads (.twb, .twbx) are refused. WebSockets are closed. A popup window is
  closed as soon as it opens. ``allow`` (crawl.py passes robots.txt for hosts that are not government hosts) can
  refuse more.
- Public addresses only: each host is resolved with ``fetch.public_addresses`` before the page is opened and
  before any request to it goes out, and a host that resolves to a private, loopback, link-local or metadata
  address is refused. Without an egress proxy only the page's own host is pinned to the address checked here
  (Chromium's ``--host-resolver-rules``), and when it is the only host allowed nothing else resolves, so a
  redirect elsewhere is never requested (the address it points to is still named in the refusal). With several
  allowed hosts, the controls for every other catalogued host are the allowlist and the public-address check
  before the request; Chromium then resolves the name again itself, so unlike fetch.py a host whose DNS answer
  changes between the check and the connection is not caught. The operator's egress proxy
  is the backstop for that.
- Each request the page's DevTools session sees is paused before it is sent, redirect steps and a cross-origin
  restart (which Chromium doesn't label a redirect; its network id shows it) included, and one off the allowlist
  or the address check is never sent. A first request so is simply not made, and the load goes on. That session sees the page, its same-site frames and its dedicated workers. What it doesn't see is
  not let start: a popup's requests are aborted, a frame of another site isn't loaded, and ``SharedWorker`` is
  removed. A redirect step off the allowed hosts refuses the fetch (``redirect_refused``, naming the host), and
  so does a frame of another allowed site, which isn't loaded.
- A redirect step or restart ``allow`` refuses is not sent either, and refuses the fetch (``robots_disallowed``).
  A frame is loaded only from the page's own host.
- ``keep_page_on_stray`` (the link finder turns it on; off for every other caller): a stray image's, script's or
  frame's step is dropped and the page kept, the page's own redirect still refusing; and an ``http`` step on an
  allowed host is asked for by ``https``.
- A block is final. A 401/403/407/429 answer, or an edge challenge page (Akamai "Access Denied", Cloudflare
  "Just a moment") whatever its status, to the page or to a data answer named in ``capture``, raises
  ``FetchRefused("blocked")`` and nothing from the load is kept: it is recorded by the caller and the fetch stops;
  it is never retried another way. The challenge text is matched in data answers as in pages: data quoting one of
  those edge-network strings would be refused too, which is taken over storing a challenge as data.
- Size caps: ``max_bytes`` for each kept body, and twice that for all of one load's together. Bytes are counted as
  they arrive (a DevTools session, decompressed sizes), and over either cap the page is closed, which ends the
  load, and the whole load is ``too_large``. The count covers documents (a frame's too) and data answers of the
  page's own process; one Chromium serves from another process (a cross-site frame, a worker) is only measured
  once it has been read.
- Pacing is the caller's (crawl.Robots): one page load per turn. The page's own scripts and its data request
  follow the page within the same load, so the pace is between page loads, not between every request.
- A file the host starts as a download (a PDF Chromium will not show as a page) is kept under the same rules:
  the download's address is checked against the allowlist, public addresses and ``allow``; it is stopped once
  more than ``max_bytes`` have arrived, or when it isn't whole within ``timeout``; a 401/403/429 or an edge challenge
  page is a final block, never asked again (``FetchRefused.final``); workbooks stay refused.
  Nothing about the download is retried another way. A page the host serves in place of the file comes back as
  that page's bytes, for the caller to read.
- What comes back is the same ``FetchResult``: the raw bytes of the page or of the downloaded file, or of the
  responses named in ``capture`` (e.g. Tableau's ``/bootstrapSession/``), each with its sha256 and
  ``retrieved_at``, for the same hash-addressed raw store. With ``rendered`` the page's bytes are instead the
  document as it stands after its scripts ran (for finding links a script adds); the answer is checked for a block
  first, and the rendered document for a challenge page.
"""

from __future__ import annotations

import base64
import functools
import hashlib
import ipaddress
import logging
import mimetypes
import os
import re
import time
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final
from urllib.parse import urljoin, urlsplit

from health_data_registry import fetch as _fetch
from health_data_registry.access import CONDITIONAL, NotModified
from health_data_registry.fetch import (
    USER_AGENT,
    FetchRefused,
    FetchResult,
    _proxy_from_env,
    require_installed,
    validate_url,
)

logger = logging.getLogger(__name__)

SKIPPED_RESOURCES: Final = frozenset({"image", "font", "media"})
CAPTURE_WAIT_S: Final = 30.0
# For a picture: how long to wait for the page to go quiet, and then for its charts to draw.
PICTURE_SETTLE_S: Final = 15
PICTURE_DRAW_S: Final = 8
# Bounds on the picture step: each frame's text, the height pictured (CSS pixels) and the PNG kept.
PICTURE_TEXT_S: Final = 5
PICTURE_FRAMES: Final = 10
PICTURE_HEIGHT: Final = 4000
PICTURE_MAX_BYTES: Final = 15_000_000
# What a pictured load draws besides what a plain load asks for.
DRAWN_RESOURCES: Final = frozenset({"image", "font"})
# Twice the pixels for a picture: text recognition reads the small print of a footnote.
PICTURE_WIDTH: Final = 1400
PICTURE_CONTEXT: Final = {"viewport": {"width": PICTURE_WIDTH, "height": 1000}, "device_scale_factor": 2}
# When a load is done. A page read for a data answer (capture) is done once that answer is in, which is waited for
# apart: a dashboard can keep asking its server for things and never go quiet, and its data were then lost.
LOADED_AT: Final = {False: "networkidle", True: "domcontentloaded"}
BROWSER_ENV: Final = ("HOME", "PATH", "TMPDIR", "LANG", "LC_ALL", "TZ", "FONTCONFIG_PATH", "LD_LIBRARY_PATH")
TOTAL_BODY_CAPS: Final = 2  # all of one load's kept bodies together, in multiples of the cap on each
BLOCK_STATUSES: Final = frozenset({401, 403, 407, 429})
# Text an edge network serves instead of the page or its data when it refuses a client.
_CHALLENGE: Final = re.compile(
    rb"(?i)(<title>\s*Access Denied\s*</title>|Reference&#32;&#35;|errors\.edgesuite\.net|"
    rb"<title>\s*Just a moment\.\.\.\s*</title>|cf-chl-|challenges\.cloudflare\.com|<title>\s*Attention Required)"
)
_WORKBOOK: Final = re.compile(r"(?i)\.twbx?$")

PlaywrightFactory = Callable[[], AbstractContextManager[Any]]
Resolver = Callable[[str], Sequence[str]]


@dataclass(frozen=True)
class PagePicture:
    """The loaded page as a person would see it: a PNG of it and the text it carries."""

    png: bytes
    text: str
    taken_at: str  # ISO 8601, UTC


@dataclass(frozen=True)
class BrowserResult:
    """The page as the browser received it, and the responses captured while it loaded."""

    page: FetchResult
    captured: tuple[FetchResult, ...]
    picture: PagePicture | None = None
    late_block: int | None = (
        None  # a block answered during the picture: the data stand, the host is not asked again
    )


def _default_factory() -> AbstractContextManager[Any]:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as e:  # pragma: no cover - depends on the optional extra being installed
        raise FetchRefused(
            "browser_unavailable",
            "This source needs a browser to read, and none is installed here (install the 'browser' extra).",
        ) from e
    return sync_playwright()


def request_allowed(url: str, allowed_hosts: frozenset[str]) -> bool:
    """True when a request the page makes may go out: HTTPS to a catalogued host, and not a workbook file."""
    try:
        validate_url(url, allowed_hosts)
    except FetchRefused:
        return False
    return not _WORKBOOK.search(urlsplit(url).path)


def is_blocked(status: int, body: bytes) -> bool:
    """True when the host refused the client (a block or an edge challenge), rather than serving the page."""
    return status in BLOCK_STATUSES or bool(_CHALLENGE.search(body[:200_000]))


def _result(
    url: str, final_url: str, status: int, body: bytes, headers: Any
) -> FetchResult:  # headers: the answer's, lower-case names, as Playwright gives them
    return FetchResult(
        url=url,
        final_url=final_url,
        status=status,
        content=body,
        content_type=headers.get("content-type"),
        sha256=hashlib.sha256(body).hexdigest(),
        retrieved_at=datetime.now(UTC),
        etag=headers.get("etag"),
        last_modified=headers.get("last-modified"),
    )


def _watch_unchanged(context: Any, page: Any, seen: list[int], validators: Any) -> None:
    """Note a 304 to a conditional load. Chromium keeps nothing from an earlier visit, so it abandons such a load and
    Playwright hears no response; the DevTools session still says what the host answered."""
    if not validators:
        return
    session = context.new_cdp_session(page)
    session.on(
        "Network.responseReceivedExtraInfo",
        lambda event: seen.append(304) if event.get("statusCode") == 304 else None,
    )
    session.send("Network.enable")


def _go_on(route: Any, url: str, validators: dict[str, str] | None) -> None:
    """Let a request out; the page's own navigation carries the saved copy's validators, when there are any."""
    request = route.request
    if validators and request.url == url and request.is_navigation_request():
        route.continue_(headers={**request.headers, **validators})
    else:
        route.continue_()


@contextmanager
def _unchanged_or(seen: list[int]) -> Iterator[None]:
    """A load the host answered 304 is NotModified, whatever Chromium then made of the abandoned page."""
    try:
        yield
    except FetchRefused:
        if not seen:
            raise
    if seen:
        raise NotModified


def _host(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def _content_length_too_large(headers: Any, max_bytes: int) -> bool:
    raw = str(headers.get("content-length") or "").strip() if hasattr(headers, "get") else ""
    if not (raw.isascii() and raw.isdigit()):
        return False
    return len(raw) > 20 or int(raw) > max_bytes


def _is_data(url: str, capture: Sequence[str]) -> bool:
    """Whether an address is one of the data answers the caller asked to keep."""
    path = urlsplit(url).path
    return any(c in path for c in capture)


def _wait_for_data(
    page: Any,
    capture: Sequence[str],
    sent: list[str],
    failed: list[str],
    kept: Sequence[list[Any]],
    first: float,
    until: float,
) -> None:
    """Let the page run until one of ``kept`` holds an answer, never past ``until`` (time.monotonic): the end of the
    one budget the page load and this wait share. The page has ``first`` seconds to ask for its data; once that
    request is in ``sent`` (and has not failed), a slow server or a large answer gets all that is left."""
    start = time.monotonic()
    while capture and not any(kept):
        now = time.monotonic()
        asked = sum(_is_data(u, capture) for u in sent) > sum(_is_data(u, capture) for u in failed)
        left = until - now if asked else min(until - now, start + first - now)
        if left <= 0:
            return
        page.wait_for_timeout(min(500.0, left * 1000))


class _LargeBodies:
    """The data answers the browser's own short-lived cache is too small for.

    Chromium drops an answer of some megabytes before Playwright can read it ("evicted from inspector cache"): a
    state map on a Tableau dashboard is 30 MB. A second DevTools session on the same page, with room for one answer
    of ``max_bytes``, still holds it. The browser makes no further request for it.
    """

    def __init__(self, context: Any, page: Any, capture: Sequence[str], max_bytes: int) -> None:
        self._ids: dict[str, set[str]] = {}
        self._capture = capture
        self._session = context.new_cdp_session(page)
        self._session.on("Network.responseReceived", self._seen)
        self._session.send(
            "Network.enable", {"maxResourceBufferSize": max_bytes, "maxTotalBufferSize": 2 * max_bytes}
        )

    def _seen(self, event: Any) -> None:
        url = str(event["response"]["url"])
        if _is_data(url, self._capture):
            self._ids.setdefault(url, set()).add(event["requestId"])

    def read(self, url: str) -> bytes:
        # An address asked twice (a retry, a polled endpoint) has two answers and no way to tell them apart here,
        # so neither is read: another answer's bytes are never stored as this one.
        (request_id,) = self._ids[url]
        got = self._session.send("Network.getResponseBody", {"requestId": request_id})
        return base64.b64decode(got["body"]) if got["base64Encoded"] else got["body"].encode("utf-8")


class _ByteCap:
    """Ends a load once a kept answer, or all of them together, is over its cap, without waiting for the rest.

    Playwright hands a body over only when it is whole, so a DevTools session of its own counts each chunk as it
    arrives. ``stop`` closes the page, which ends a request part way, and records why in ``oversized``.
    """

    def __init__(
        self, context: Any, page: Any, capture: Sequence[str], max_bytes: int, oversized: list[str]
    ) -> None:
        self._page = page
        self._capture = capture
        self._max = max_bytes
        self._oversized = oversized
        self._urls: dict[str, str] = {}  # request id -> address, of the answers that may be kept
        self._sizes: dict[str, int] = {}
        self.stopped = False  # set once the load's outcome is settled (_settle)
        session = context.new_cdp_session(page)
        session.on("Network.responseReceived", self._seen)
        session.on("Network.dataReceived", self._arrived)
        session.send("Network.enable")

    def _seen(self, event: Any) -> None:
        url = str(event["response"]["url"])
        if event.get("type") == "Document" or _is_data(url, self._capture):
            self._urls[event["requestId"]] = url

    def _arrived(self, event: Any) -> None:
        request = event["requestId"]
        if self.stopped or request not in self._urls:
            return
        self._sizes[request] = self._sizes.get(request, 0) + int(event["dataLength"])
        if self._sizes[request] > self._max or sum(self._sizes.values()) > TOTAL_BODY_CAPS * self._max:
            self.stop(self._urls[request])

    def stop(self, url: str) -> None:
        first = not self._oversized
        self._oversized.append(url)
        if first:
            self._page.close()


@contextmanager
def _unless_stopped(oversized: Sequence[str]) -> Iterator[None]:
    """A load stopped at a size cap fails wherever it happened to be; the cap is the reason, reported after."""
    try:
        yield
    except Exception:  # Playwright's own error types for a closed page, and the refusals made from them
        if not oversized:
            raise


def _read_response_body(resp: Any, max_bytes: int, host: str, large: _LargeBodies | None) -> bytes | None:
    if _content_length_too_large(resp.headers, max_bytes):
        return None
    body = b""
    for read in (resp.body, *([functools.partial(large.read, resp.url)] if large else [])):
        try:
            body = read()
            break
        except Exception:  # noqa: BLE001 - Playwright raises its own error types when a body is gone
            logger.info("browser fetch: a response from %s had no readable body", host)
    return None if len(body) > max_bytes else body


def _await_page_body(
    page: Any, response: Any, documents: list[FetchResult], oversized: list[str], left: float
) -> None:
    """Wait for the shown page's bytes, up to ``left`` seconds. goto returns once the page is parsed, while a large
    page is still being handed over; closing the browser then would leave it empty."""
    start = time.monotonic()
    while response is not None and not oversized and time.monotonic() - start < left:
        if any(doc.final_url == response.url for doc in documents):
            return
        page.wait_for_timeout(50)


def _document(page: Any, host: str, rendered: bool) -> bytes | None:
    if not rendered:
        return None
    try:
        return str(page.content()).encode("utf-8")
    except Exception as e:  # Playwright raises its own error types while a page is moving
        raise FetchRefused("connect_failed", f"The browser could not read the page from {host}.") from e


def _rendered(main: FetchResult, dom: bytes | None, max_bytes: int, host: str) -> FetchResult:
    """``main`` with the rendered document as its bytes, under the same size cap and challenge check."""
    if dom is None:
        return main
    if len(dom) > max_bytes:
        raise FetchRefused("too_large", f"A response from {host} is larger than the limit; it was not kept.")
    if is_blocked(main.status, dom):
        raise FetchRefused(
            "blocked",
            f"{host} showed this program a challenge page, so nothing was fetched. This is recorded and not "
            "worked around.",
            status=main.status,
        )
    headers = {"content-type": main.content_type, "etag": main.etag, "last-modified": main.last_modified}
    return _result(main.url, main.final_url, main.status, dom, headers)


def _proxy_server() -> str | None:
    parsed = _proxy_from_env()
    if parsed is None:
        return None
    host = f"[{parsed.host}]" if ":" in parsed.host else parsed.host
    return f"http://{host}:{parsed.port}"


def _stray_hosts(strays: Sequence[str]) -> str:
    hosts = sorted({_host(u) or "(unknown)" for u in strays})
    return ", ".join(hosts)


def _download_started(error: BaseException) -> bool:
    """Playwright raises when Chromium starts a download instead of showing the navigation as a page."""
    return "download is starting" in str(error).lower()


def _redirect_refused(host: str, strays: Sequence[str]) -> FetchRefused:
    bad_hosts = _stray_hosts(strays)
    logger.warning("browser fetch: %s redirected to disallowed host(s): %s", host, bad_hosts)
    return FetchRefused(
        "redirect_refused",
        f"The page at {host} sent the browser to an address outside the catalogued publisher hosts "
        f"({bad_hosts}), so nothing from this load was kept.",
    )


def _points_to(resp: Any) -> list[str]:
    """Where a redirect answer points. With no other name resolving, the browser never gets an answer from there."""
    location = resp.headers.get("location") if 300 <= int(resp.status) < 400 else None
    return [urljoin(resp.url, location)] if location else []


def _goto_failed(error: Exception, host: str, downloads: Sequence[Any], strays: Sequence[str]) -> bool:
    """True when the browser started a download; otherwise the navigation error is raised as a refusal."""
    if downloads or _download_started(error):
        return True
    if strays:
        raise _redirect_refused(host, strays) from error
    if "Timeout" in type(error).__name__:
        raise FetchRefused("timeout", f"{host} took too long to load the page.") from error
    raise FetchRefused("connect_failed", f"The browser could not load the page from {host}.") from error


def _await_download(
    page: Any, downloads: list[Any], documents: Sequence[FetchResult], timeout: float
) -> None:
    """The download event can arrive just after goto reports that a download started. None follows a file the host
    refused: its answer ends the wait."""
    start = time.monotonic()
    limit = min(timeout, 5.0)
    while not downloads and all(d.status < 400 for d in documents) and time.monotonic() - start < limit:
        page.wait_for_timeout(50)


class _DownloadProgress:
    """How much of a download has arrived. Playwright's own calls for a file wait for all of it, however large or
    slow; a DevTools session on the page hears each step, so a download can be stopped part way."""

    def __init__(self, context: Any, page: Any) -> None:
        self._page = page
        self._ids: dict[str, str] = {}  # each download's address -> the id its steps carry
        self._bytes: dict[str, int] = {}
        self._ended: set[str] = set()
        session = context.new_cdp_session(page)
        session.on("Page.downloadWillBegin", self._begin)
        session.on("Page.downloadProgress", self._step)
        session.send("Page.enable")

    def _begin(self, event: Any) -> None:
        self._ids[str(event["url"])] = str(event["guid"])

    def _step(self, event: Any) -> None:
        guid = str(event["guid"])
        size = max(int(event["receivedBytes"]), int(event["totalBytes"]))
        self._bytes[guid] = max(self._bytes.get(guid, 0), size)
        if event["state"] != "inProgress":
            self._ended.add(guid)

    def wait(self, download: Any, max_bytes: int, timeout: float, host: str) -> None:
        """Until this download ends, for at most ``timeout`` seconds and ``max_bytes`` (the size the publisher states
        counts as soon as it is known). Another download's steps never count for it."""
        start = time.monotonic()

        def mine() -> str:
            return self._ids.get(str(download.url), "")

        while self._bytes.get(mine(), 0) <= max_bytes and mine() not in self._ended:
            if time.monotonic() - start >= timeout:
                download.cancel()
                raise FetchRefused("timeout", f"{host} took too long to send the file.")
            self._page.wait_for_timeout(50)
        if self._bytes.get(mine(), 0) > max_bytes:
            download.cancel()
            raise FetchRefused(
                "too_large", f"A response from {host} is larger than the limit; it was not kept."
            )


def _read_download(download: Any, max_bytes: int, host: str) -> bytes:
    """The downloaded file's bytes, refused when the download failed or is larger than ``max_bytes``."""
    failure = download.failure()
    if failure:
        raise FetchRefused("connect_failed", f"The browser could not download the file from {host}.")
    path = download.path()
    if path is None:
        raise FetchRefused("connect_failed", f"The browser got no file from {host}.")
    name = os.fspath(path)
    if os.path.getsize(name) > max_bytes:
        raise FetchRefused("too_large", f"A response from {host} is larger than the limit; it was not kept.")
    with open(name, "rb") as fh:
        body = fh.read(max_bytes + 1)
    if len(body) > max_bytes:
        raise FetchRefused("too_large", f"A response from {host} is larger than the limit; it was not kept.")
    return body


def _workbook_download(download: Any) -> bool:
    suggested = str(getattr(download, "suggested_filename", "") or "")
    return bool(_WORKBOOK.search(urlsplit(str(download.url)).path) or _WORKBOOK.search(suggested))


def _cancel_all(downloads: Sequence[Any]) -> None:
    for download in downloads:
        download.cancel()


def _allowed_download(
    download: Any,
    *,
    host: str,
    allowed_hosts: frozenset[str],
    reached: Callable[[str], bool],
    allow: Callable[[str], bool] | None,
    strays: list[str],
) -> bool:
    """True when this download may be kept. A stray address is recorded and the download cancelled."""
    download_url = str(download.url)
    if _workbook_download(download):
        download.cancel()
        raise FetchRefused(
            "connect_failed",
            f"The browser started a workbook download from {host}; it was not kept.",
            final=True,
        )
    if not reached(download_url) or not request_allowed(download_url, allowed_hosts):
        download.cancel()
        strays.append(download_url)
        return False
    if allow is not None and not allow(download_url):
        download.cancel()
        raise FetchRefused(
            "robots_disallowed",
            f"The publisher's robots.txt at {host} asks automated tools not to read this address, so it was not "
            "fetched.",
        )
    return True


@dataclass
class _DownloadGuards:
    """The checks a kept download meets, the same ones a page meets."""

    asked: str
    host: str
    allowed_hosts: frozenset[str]
    reached: Callable[[str], bool]
    allow: Callable[[str], bool] | None
    max_bytes: int
    documents: list[FetchResult]
    strays: list[str]
    progress: _DownloadProgress
    timeout: float


def _keep_download(downloads: list[Any], guards: _DownloadGuards) -> FetchResult | None:
    """The one file this load downloaded, under the same guards as a page. None when there is no file to keep: none
    was started, or the page shown is the answer and the file came beside it. A page that then went to the file has
    the file's own, unreadable response as its last document, and the file is the answer."""
    if not downloads or (guards.documents and guards.documents[-1].content):
        _cancel_all(downloads)
        return None
    if len(downloads) != 1:
        _cancel_all(downloads)
        raise FetchRefused(
            "connect_failed",
            f"The browser started more than one download from {guards.host}; none was kept.",
            final=True,
        )
    download = downloads[0]
    if not _allowed_download(
        download,
        host=guards.host,
        allowed_hosts=guards.allowed_hosts,
        reached=guards.reached,
        allow=guards.allow,
        strays=guards.strays,
    ):
        return None
    guards.progress.wait(download, guards.max_bytes, guards.timeout, guards.host)
    body = _read_download(download, guards.max_bytes, guards.host)
    seen = guards.documents[-1] if guards.documents else None
    status = seen.status if seen is not None else 200
    kind = (
        "application/pdf" if body.startswith(b"%PDF") else (seen.content_type if seen is not None else None)
    )
    validators = {} if seen is None else {"etag": seen.etag, "last-modified": seen.last_modified}
    return _result(guards.asked, str(download.url), status, body, {"content-type": kind, **validators})


@dataclass
class _Redirects:
    """What the rules make of each of the page's requests before it is sent."""

    allowed_hosts: frozenset[str]
    reached: Callable[[str], bool]
    allow: Callable[[str], bool] | None
    strays: list[str]  # addresses off the rules that an answer led to
    keep_page: bool = False  # a stray image, script or frame is dropped, not the page
    unsent: Counter[str] = field(default_factory=Counter)  # steps never sent that don't refuse the page
    upgraded: set[str] = field(default_factory=set)  # http steps asked for by https instead
    closed: list[str] = field(default_factory=list)  # the page's own redirect that ``allow`` refused
    failed: list[FetchRefused] = field(default_factory=list)  # what ``allow`` itself raised
    blocked: list[str] = field(
        default_factory=list
    )  # other redirect steps off the rules: they refuse as strays
    asked: set[str] = field(default_factory=set)  # each request's network id, which its redirect steps keep
    main_frame: str | None = None
    host: str = ""  # the host the page was asked from
    picture: bool = False  # a pictured load: an image or font that strays is just not drawn
    opens: Callable[[str], bool] | None = None  # which addresses the page's own redirect may lead to
    unopened: list[str] = field(default_factory=list)  # one that did and was not sent
    within: Callable[[str], bool] | None = (
        None  # on the allowed hosts, where the page's own redirect may lead
    )

    def unwanted(self, request: Any, skipped: frozenset[str], page: Any) -> bool:
        """What ``route`` never lets out: a resource not loaded, a popup's request (its redirects would go unseen), and
        another site's frame (its own process, whose requests would go unseen)."""
        if request.resource_type in skipped:
            return True
        frame = None
        with suppress(Exception):  # Playwright has no frame yet for a popup's own navigation
            frame = request.frame
        if frame is None or getattr(frame, "page", page) is not page:
            return True
        framed = request.is_navigation_request() and frame.parent_frame is not None
        if not framed or _host(request.url) == self.host:
            return False
        if not self.keep_page and self.reached(request.url):
            self.strays.append(request.url)  # it was to be loaded: a page short of a frame is not a whole one
        return True

    def watch(self, context: Any, page: Any) -> None:
        # A popup's and a shared worker's requests are not this session's to judge, so neither starts.
        context.add_init_script(_NO_NEW_CONTEXTS)
        session = context.new_cdp_session(page)
        tree = session.send("Page.getFrameTree") or {}
        self.main_frame = tree.get("frameTree", {}).get("frame", {}).get("id")

        def paused(event: Any) -> None:
            method, extra = "Fetch.failRequest", {"errorReason": "BlockedByClient"}
            try:
                method, extra = self._verdict(event) or (method, extra)
            except FetchRefused as e:  # what ``allow`` raised: kept, and raised after the load
                self.failed.append(e)
            finally:  # whatever happens, the request is answered, and unsent unless a verdict said otherwise
                with suppress(Exception):  # the page closed first, so nothing is sent
                    session.send(method, {"requestId": event["requestId"], **extra})

        session.on("Fetch.requestPaused", paused)
        session.send("Fetch.enable", {"patterns": [{"urlPattern": "*", "requestStage": "Request"}]})

    def _verdict(self, event: Any) -> tuple[str, dict[str, Any]] | None:
        """How this paused request goes on; None when it is not to be sent."""
        url = str(event["request"]["url"])
        redirected = self._goes_on(event)
        top = event.get("resourceType") == "Document" and (
            self.main_frame is None or event.get("frameId") == self.main_frame
        )
        if redirected and self._turned_back(event, url, top):
            return None
        if redirected and (secure := self._upgrade(url)):
            headers = [{"name": "Location", "value": secure}]
            return "Fetch.fulfillRequest", {"responseCode": 307, "responseHeaders": headers}
        if not self.reached(url):
            if redirected:  # a first request off the rules is just not made, as ever
                self._refused(url, top, str(event.get("resourceType")))
        elif redirected and self.allow is not None and not self.allow(url):
            if top or not self.keep_page:  # only the link finder goes on without what was closed
                self.closed.append(url)
        else:
            return "Fetch.continueRequest", {}
        return None

    def _goes_on(self, event: Any) -> bool:
        """A redirect step. A cross-origin restart carries no redirect mark, only the id of the request it restarts."""
        network = event.get("networkId", event["requestId"])
        redirected = "redirectedRequestId" in event or network in self.asked
        self.asked.add(network)
        return redirected

    def _upgrade(self, url: str) -> str | None:
        """The ``https`` address the link finder asks for instead of an ``http`` step on an allowed host."""
        secure = "https://" + url[len("http://") :]
        if not (self.keep_page and url.startswith("http://") and request_allowed(secure, self.allowed_hosts)):
            return None
        self.upgraded.add(_plain(url))
        return secure

    def _turned_back(self, event: Any, url: str, top: bool) -> bool:
        """A redirect step that isn't taken whatever the allowlist says: the page's own into an address the caller
        never opens, or a frame's to another site."""
        if not top:
            return self._leaving(event, url)
        if self.within is not None and self.reached(url) and not self.within(url):
            self.strays.append(url)  # an allowed host, but not the part of it this load may read
            return True
        if self.opens is None or self.opens(url):
            return False
        self.unopened.append(url)
        return True

    def _leaving(self, event: Any, url: str) -> bool:
        """A frame on its way to another site, which is not loaded."""
        if event.get("resourceType") != "Document" or _host(url) == self.host:
            return False
        self._refused(url, not self.keep_page)
        return True

    def _refused(self, url: str, own_redirect: bool, kind: str = "") -> None:
        if self.picture and kind in ("Image", "Font"):
            return
        if own_redirect:
            self.strays.append(url)
        elif self.keep_page:
            self.unsent[_plain(url)] += 1
        else:
            self.blocked.append(url)

    def judged(self, host: str) -> list[str]:
        """Once the load is over: the stray addresses that refuse it. ``aborted``: first requests ``route`` already
        stopped, which no answer led to. A redirect ``allow`` refused, or its own failure, is raised."""
        if self.failed:
            self.failed[0].final = True  # a refusal, never asked again
            raise self.failed[0]
        if self.closed:
            raise _closed_by_robots(host)
        if self.unopened:
            raise _never_opened(host)
        return self.sent_astray()

    def sent_astray(self) -> list[str]:
        forgiven = self.unsent.copy()  # one for each step dropped, never every use of its address
        astray = list(self.blocked)  # stopped here, so no answer comes to be judged by
        for url in self.strays:
            if _plain(url) in self.upgraded:
                continue
            if forgiven[_plain(url)] > 0:
                forgiven[_plain(url)] -= 1
                continue
            astray.append(url)
        return astray


# A popup's and a shared worker's requests are not the page's DevTools session's to judge, so neither starts;
# a page may still move itself with window.open.
_NO_NEW_CONTEXTS: Final = """(() => {
  const open = window.open.bind(window);
  window.open = (url, target, features) =>
    ["_self", "_top", "_parent"].includes(String(target).toLowerCase()) ? open(url, target, features) : null;
  window.SharedWorker = undefined;
})()"""


def _never_opened(host: str) -> FetchRefused:
    return FetchRefused(
        "redirect_refused",
        f"The page at {host} sent the browser to an address this program never opens, so it was not read.",
    )


def _plain(url: str) -> str:
    """One spelling of an address: DevTools writes a bare host with a slash, a Location header may not."""
    parts = urlsplit(url)
    host = parts.netloc.lower().removesuffix(":80").removesuffix(":443")
    return f"{parts.scheme}://{host}{parts.path or '/'}?{parts.query}"


def _closed_by_robots(host: str) -> FetchRefused:
    return FetchRefused(
        "robots_disallowed",
        f"The publisher's robots.txt at {host} asks automated tools not to read this address, so it was not "
        "fetched.",
    )


def _open_page(
    page: Any,
    url: str,
    capture: Sequence[str],
    timeout: float,
    host: str,
    downloads: list[Any],
    redirects: _Redirects,
) -> tuple[Any, bool]:
    """Load the page. The second value is true when Chromium started a download instead."""
    try:
        return page.goto(url, wait_until=LOADED_AT[bool(capture)], timeout=timeout * 1000), False
    except FetchRefused:
        raise
    except Exception as e:  # noqa: BLE001 - Playwright's TimeoutError and navigation errors
        if redirects.failed:
            redirects.judged(host)
        if redirects.closed or redirects.unopened:
            redirects.judged(host)
        return None, _goto_failed(e, host, downloads, redirects.sent_astray())


def _names_a_file(url: str) -> bool:
    """Whether an address names a file (report.pdf), not a page."""
    kind = mimetypes.guess_type(urlsplit(url).path)[0]
    return kind is not None and kind not in ("text/html", "application/xhtml+xml")


def _check_answer(
    documents: Sequence[FetchResult], host: str, *, file: bool, data: Sequence[int] = ()
) -> None:
    """Refuse what the host answered with, unless it is the page or the file. The answers are read before anything
    is made of a missing page: Chromium starts no download for a file the host refuses, so its status is all there
    is. A refusal of a ``file`` is never asked again. ``data``: the statuses of captured answers that were blocks."""
    refused = [*data, *(d.status for d in documents if is_blocked(d.status, d.content))]
    if refused:
        raise FetchRefused(
            "blocked",
            f"{host} refused this program's request (its firewall or edge network blocked it), so nothing was "
            "fetched. This is recorded and not worked around.",
            status=refused[-1],
            final=file,
        )
    if documents and documents[-1].status != 200:
        status = documents[-1].status
        raise FetchRefused("http_error", f"The publisher answered with status {status}.", status=status)


def _unpictured(
    oversized: Sequence[str], refusals: Sequence[int], documents: Sequence[FetchResult]
) -> list[object]:
    """Why no picture is taken of this load: a size cap, or a refusal, after which the page is not kept open."""
    challenged = [d.url for d in documents if is_blocked(d.status, d.content)]
    return [*oversized, *refusals, *challenged]


@contextmanager
def _counting_late_blocks(late_blocks: Sequence[int], host: str) -> Iterator[None]:
    """A load that fails anyway, with a block answered while it was pictured, is refused as blocked: the host is
    recorded and not asked again. A load that succeeds keeps its data (BrowserResult.late_block)."""
    try:
        yield
    except FetchRefused as e:
        if not late_blocks or e.code == "blocked":
            raise
        raise FetchRefused(
            "blocked",
            f"{host} refused this program's request (its firewall or edge network blocked it), so nothing was "
            "fetched. This is recorded and not worked around.",
            status=late_blocks[0],
        ) from e


@contextmanager
def _naming_the_refuser(refusers: Sequence[str], answers: Sequence[FetchResult]) -> Iterator[None]:
    """A block says which host answered it: after a redirect that is not the host that was asked, and it is the
    one to leave alone. ``answers`` is read when the block is raised, so it may still be filling now."""
    try:
        yield
    except FetchRefused as e:
        if e.code == "blocked":
            blocked = [*refusers, *(_host(r.final_url) for r in answers if is_blocked(r.status, r.content))]
            e.host = next(reversed(blocked), None)
        raise


def _check_load(
    host: str,
    strays: Sequence[str],
    oversized: Sequence[str],
    refusals: Sequence[int],
    documents: Sequence[FetchResult],
    captured: Sequence[FetchResult],
    *,
    file: bool,
) -> None:
    """What refuses a whole load once the browser is closed: a stray address, a block in any answer (``refusals``:
    those told by their status, whatever their size), a size cap, then the page's own status."""
    if strays:
        raise _redirect_refused(host, strays)
    blocked = [
        *refusals,
        *(r.status for r in (*captured, *documents) if is_blocked(r.status, r.content)),
    ]
    if oversized and not blocked:  # a block is the stronger answer: it stops the host
        raise FetchRefused("too_large", f"A response from {host} is larger than the limit; it was not kept.")
    _check_answer(documents, host, file=file, data=blocked)


def _finish_load(
    page: Any,
    *,
    started_download: bool,
    downloads: list[Any],
    timeout: float,
    asked: str,
    host: str,
    allowed_hosts: frozenset[str],
    reached: Callable[[str], bool],
    allow: Callable[[str], bool] | None,
    max_bytes: int,
    documents: list[FetchResult],
    strays: list[str],
    capture: Sequence[str],
    sent: list[str],
    failed: list[str],
    captured: list[FetchResult],
    oversized: list[str],
    capture_wait: float,
    until: float,
    progress: _DownloadProgress,
) -> bool:
    """Keep a started download, or wait for the data a page was opened to capture. True when a file was kept."""
    went_to_file = started_download or bool(documents and not documents[-1].content)
    if went_to_file:
        _await_download(page, downloads, documents, timeout)
    guards = _DownloadGuards(
        asked, host, allowed_hosts, reached, allow, max_bytes, documents, strays, progress, timeout
    )
    kept = _keep_download(downloads, guards)
    if kept is not None:
        documents[:] = [kept]
        return True
    if not started_download:
        _wait_for_data(page, capture, sent, failed, (captured, oversized), capture_wait, until)
    return False


def _for_picture(picture: bool, launch: dict[str, Any]) -> tuple[frozenset[str], dict[str, Any]]:
    """The resource types not loaded, and the browser context's extra settings.

    A redirect does not pass through route(), so images and fonts are loaded only where no name but the page's host
    resolves: there one that redirects elsewhere is never requested, and is simply not drawn.
    """
    if not picture:
        return SKIPPED_RESOURCES, {}
    alone = any("~NOTFOUND" in a for a in launch.get("args", []))
    return (frozenset({"media"}) if alone else SKIPPED_RESOURCES), PICTURE_CONTEXT


def _strayed(resp: Any, chain: list[str], reached: Callable[[str], bool], picture: bool) -> list[str]:
    """The addresses of an answer that the rules don't allow. On a pictured load an image or font never counts: it
    is loaded only where a redirect elsewhere is never requested (_for_picture), so it is just not drawn."""
    if picture and resp.request.resource_type in DRAWN_RESOURCES:
        return []
    return [u for u in [resp.url, *chain, *_points_to(resp)] if not reached(u)]


def _settle(page: Any, cap: _ByteCap, listener: Callable[[Any], None], late_blocks: list[int]) -> None:
    """The load's outcome is settled before a picture: nothing that arrives while the page is drawn is kept, counted
    or able to refuse the load. A block is still noted."""
    cap.stopped = True
    page.remove_listener("response", listener)

    def blocked(resp: Any) -> None:
        if int(resp.status) in BLOCK_STATUSES and resp.request.resource_type not in DRAWN_RESOURCES:
            late_blocks.append(int(resp.status))

    page.on("response", blocked)


def _take_picture(
    page: Any,
    wanted: bool,
    stopped: Sequence[object],
    cap: _ByteCap,
    listener: Callable[[Any], None],
    late_blocks: list[int],
) -> PagePicture | None:
    """A picture of the whole page and the text of its frames, once its charts have drawn. None when the browser
    can't give one: the data answer already captured is what the load is for, and never fails for a picture."""
    if not wanted or stopped:  # ``stopped``: a load cut at a size cap, or refused (_unpictured)
        return None
    try:
        _settle(page, cap, listener, late_blocks)
        try:
            page.wait_for_load_state("networkidle", timeout=PICTURE_SETTLE_S * 1000)
        except Exception:  # noqa: BLE001 - a dashboard that keeps asking its server never goes quiet
            logger.info("browser fetch: the page did not go quiet before its picture")
        page.wait_for_timeout(PICTURE_DRAW_S * 1000)
        texts = []
        for frame in page.frames[:PICTURE_FRAMES]:
            try:
                texts.append(str(frame.locator("body").inner_text(timeout=PICTURE_TEXT_S * 1000)))
            except Exception:  # noqa: BLE001 - a frame that left while it was read
                logger.info("browser fetch: a frame's text could not be read")
        clip = {"x": 0, "y": 0, "width": PICTURE_WIDTH, "height": PICTURE_HEIGHT}
        png = page.screenshot(full_page=True, clip=clip, type="png", timeout=PICTURE_SETTLE_S * 1000)
    except Exception as e:  # noqa: BLE001 - Playwright raises its own error types
        logger.info("browser fetch: no picture of the page (%s)", type(e).__name__)
        return None
    if len(png) > PICTURE_MAX_BYTES:
        logger.info("browser fetch: the picture of the page is too large to keep")
        return None
    return PagePicture(png, "\n".join(texts), datetime.now(UTC).isoformat())


def _pin_rule(host: str, address: str) -> str:
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    return f"MAP {host} {'[' + str(ip) + ']' if ip.version == 6 else str(ip)}"


def _launch_options(host: str, address: str, only_host: bool, alone: bool) -> dict[str, Any]:
    """How Chromium is started: through the operator's proxy, else with the page's host pinned to the address
    checked here, and with ``only_host``, or when it is the only host allowed (``alone``), no other name or address
    resolving at all."""
    proxy = _proxy_server()
    if proxy and only_host:
        raise FetchRefused(
            "only_host_unavailable",
            f"Under an egress proxy the browser can't be kept to {host} alone, so nothing was opened.",
        )
    if proxy:
        return {"proxy": {"server": proxy}}
    rules = _pin_rule(host, address) + (",MAP * ~NOTFOUND" if only_host or alone else "")
    return {"args": [f"--host-resolver-rules={rules}"]}


def _launch(pw: Any, options: dict[str, Any]) -> Any:
    try:
        return pw.chromium.launch(**options)
    except Exception as e:  # Playwright's own error advises a download from outside the lockfile
        raise FetchRefused(
            "browser_unavailable",
            "This source needs a browser to read, and the browser installed here could not be started, so "
            "nothing was fetched. Ask whoever maintains this installation to run it in the project's pinned "
            "Playwright image, which carries the matching browser.",
        ) from e


def browser_fetch(
    url: str,
    *,
    allowed_hosts: frozenset[str],
    capture: Sequence[str] = (),
    rendered: bool = False,
    timeout: float = 90.0,
    max_bytes: int = 50_000_000,
    capture_wait: float = CAPTURE_WAIT_S,
    allow: Callable[[str], bool] | None = None,
    resolve: Resolver | None = None,
    playwright: PlaywrightFactory = _default_factory,
    only_host: bool = False,
    picture: bool = False,
    keep_page_on_stray: bool = False,
    opens: Callable[[str], bool] | None = None,
    within: Callable[[str], bool] | None = None,
) -> BrowserResult:
    """Open ``url`` in headless Chromium under the rules in the module doc.

    Args:
        url: the catalogued page.
        allowed_hosts: hosts the page and its requests may reach; everything else is aborted.
        capture: substrings of response paths whose bodies are kept (e.g. "/bootstrapSession/").
        rendered: return the document after its scripts ran, not the bytes the host sent for it.
        timeout: the budget, in seconds, for loading the page and waiting for its data, both together; a file the
            page starts as a download gets as long again.
        max_bytes: cap on each kept body; all of one load's together may be twice this.
        capture_wait: how long to wait, after the page settles, for the page to ask for its data; once it has, the
            answer gets what is left of ``timeout``.
        allow: a further check on each request the page makes (crawl.py: robots.txt); False aborts it.
        resolve: checks a host's addresses and returns them, raising FetchRefused when one isn't public
            (default ``fetch.public_addresses``; tests pass a fake).
        playwright: factory for the Playwright context manager (tests pass a fake).
        only_host: no name but the page's own resolves, so a redirect to another host is never requested (a
            redirect does not pass through the request handler). Refused under an egress proxy, which resolves
            names itself.
        picture: also give a PagePicture of the loaded page (page_pictures.py): images and fonts are then loaded,
            from the same allowed hosts, so the page draws as a person sees it. The load is the same one.
        keep_page_on_stray: a stray image, script or frame redirect is dropped instead of refusing the page, and an
            ``http`` step on an allowed host is asked for by ``https``. For finding links, never for keeping data.
        opens: False for an address the page's own redirect is not to be followed to (``redirect_refused``).
        within: False for an address on an allowed host that this load may not be redirected to, refused like a
            redirect to another host.

    Raises:
        FetchRefused: "blocked" when the host refuses the client, "http_error" for another failed answer,
            "redirect_refused" when the page or its data ended up somewhere the rules don't allow, "too_large",
            "timeout", "blocked_address", "browser_unavailable" when Chromium can't be started, or the link checks of fetch.validate_url.
    """
    if max_bytes < 1 or not timeout > 0:
        raise ValueError("max_bytes and timeout must be positive")
    validate_url(url, allowed_hosts)
    require_installed()
    host = _host(url)
    _fetch.refuse_stopped(host)
    validators = CONDITIONAL.get()  # the saved copy's, when the page is asked for only if it changed
    unchanged: list[int] = []
    check_addresses = resolve or _fetch.public_addresses
    resolved: dict[str, Sequence[str] | None] = {}

    def public(h: str) -> bool:
        if h not in resolved:
            try:
                resolved[h] = list(check_addresses(h))
            except FetchRefused:
                resolved[h] = None
        return resolved[h] is not None

    main_addresses = check_addresses(host)  # raises before a browser is started
    resolved[host] = list(main_addresses)
    captured: list[FetchResult] = []
    aborted: list[str] = []
    refused_by_policy: list[str] = []
    strays: list[str] = []
    oversized: list[str] = []
    popups: list[Any] = []
    large: _LargeBodies | None = None
    sent: list[str] = []  # the requests the page was allowed to make
    failed: list[str] = []  # those that failed with no answer
    downloads: list[Any] = []
    kept_file = False
    dom: bytes | None = None
    refusals: list[int] = []  # the blocks among the answers that would be kept
    refusers: list[str] = []  # and the hosts that sent them
    response: Any = None
    started_download = False

    def on_download(
        download: Any,
    ) -> None:  # Playwright marks its handlers, which a bound list method can't be
        downloads.append(download)

    def route(r: Any) -> None:
        req = r.request
        if redirects.unwanted(req, skipped, page):
            r.abort()
        elif not request_allowed(req.url, allowed_hosts) or not public(_host(req.url)):
            aborted.append(req.url)
            r.abort()
        elif allow is not None and not allow(req.url):
            refused_by_policy.append(req.url)
            r.abort()
        else:
            sent.append(req.url)
            _go_on(r, url, validators)

    def reached(address: str) -> bool:
        """An address the page or its data came from, checked again after the fact (redirects skip route())."""
        return request_allowed(address, allowed_hosts) and public(_host(address))

    def chain(request: Any) -> list[str]:
        urls = []
        while request is not None:
            urls.append(str(request.url))
            request = getattr(request, "redirected_from", None)
        return urls

    documents: list[FetchResult] = []
    late_blocks: list[int] = []  # blocks answered while the page was being pictured
    shot: PagePicture | None = None

    def on_response(resp: Any) -> None:
        # Bodies are read as they arrive: once the page moves on, the browser no longer has them.
        request = resp.request
        strays.extend(_strayed(resp, chain(request), reached, picture))
        is_document = (
            request.resource_type == "document"
            and request.is_navigation_request()
            and request.frame.parent_frame is None  # the page itself, not an embedded frame
        )
        if not is_document and not _is_data(resp.url, capture):
            return
        if int(resp.status) in BLOCK_STATUSES:
            refusals.append(int(resp.status))  # before its body is read: a block is one at any size
            refusers.append(_host(resp.url))
        room = TOTAL_BODY_CAPS * max_bytes - sum(len(r.content) for r in (*documents, *captured))
        body = _read_response_body(resp, min(max_bytes, room), host, large)
        if body is None:
            cap.stop(resp.url)  # the refusal is raised once the browser is closed
            return
        result = _result(url if is_document else resp.url, resp.url, int(resp.status), body,
                         resp.headers)  # fmt: skip
        (documents if is_document else captured).append(result)

    launch = _launch_options(host, main_addresses[0], only_host, allowed_hosts <= {host})
    # Only what a browser needs: it runs publishers' scripts, so no server secret (a store's token, the signing key)
    # is ever in its environment.
    launch["env"] = {k: os.environ[k] for k in BROWSER_ENV if k in os.environ}
    skipped, extra = _for_picture(picture, launch)
    page: Any = None

    def on_page(p: Any) -> None:
        if page is not None and p is not page:  # a popup: never used, closed at once
            popups.append(p)
            p.close()

    redirects = _Redirects(
        allowed_hosts,
        reached,
        allow,
        strays,
        keep_page_on_stray,
        host=host,
        picture=picture,
        opens=opens,
        within=within,
    )
    with _unchanged_or(unchanged), playwright() as pw:
        browser = _launch(pw, launch)
        try:
            context = browser.new_context(
                user_agent=USER_AGENT,
                accept_downloads=True,
                service_workers="block",
                locale="en-US",
                **extra,
            )
            # On the context, not the page, so a popup's requests meet the same handler.
            context.route("**/*", route)
            context.route_web_socket("**/*", lambda ws: ws.close())
            context.on("page", on_page)
            page = context.new_page()
            large = _LargeBodies(context, page, capture, max_bytes) if capture else None
            cap = _ByteCap(context, page, capture, max_bytes, oversized)
            page.on("response", on_response)
            page.on("requestfailed", lambda request: failed.append(request.url))
            page.on("download", on_download)
            progress = _DownloadProgress(context, page)
            redirects.watch(context, page)
            _watch_unchanged(context, page, unchanged, validators)
            until = time.monotonic() + timeout
            with _unless_stopped(oversized):
                response, started_download = _open_page(
                    page, url, capture, timeout, host, downloads, redirects
                )
                kept_file = _finish_load(
                    page,
                    started_download=started_download,
                    downloads=downloads,
                    timeout=timeout,
                    asked=url,
                    host=host,
                    allowed_hosts=allowed_hosts,
                    reached=reached,
                    allow=allow,
                    max_bytes=max_bytes,
                    documents=documents,
                    strays=strays,
                    capture=capture,
                    sent=sent,
                    failed=failed,
                    captured=captured,
                    oversized=oversized,
                    capture_wait=capture_wait,
                    until=until,
                    progress=progress,
                )
                if not kept_file:
                    _await_page_body(page, response, documents, oversized, until - time.monotonic())
                    dom = _document(page, host, rendered)
                    stopped = _unpictured(oversized, refusals, documents)
                    shot = _take_picture(page, picture, stopped, cap, on_response, late_blocks)
        finally:
            browser.close()
    asked_for_file = any(_names_a_file(u) for u in (url, *(d.final_url for d in documents)))
    file = started_download or kept_file or asked_for_file
    with _counting_late_blocks(late_blocks, host):
        with _naming_the_refuser(refusers, (*captured, *documents)):
            _check_load(host, redirects.judged(host), oversized, refusals, documents, captured, file=file)
        if (response is None and not kept_file) or not documents:  # nothing reached the page
            raise FetchRefused("connect_failed", f"The browser got no answer from {host}.")
        main = documents[-1]  # after any redirect, the page that was shown, or the file it went to
        if not main.content and not captured:  # never an empty page as a success
            raise FetchRefused("connect_failed", f"The browser got an empty answer from {host}.")
        main = _rendered(main, dom, max_bytes, host)
    if aborted:
        logger.info("browser fetch: %d requests to other hosts were not made (host=%s)", len(aborted), host)
    if refused_by_policy:
        logger.info("browser fetch: %d requests robots.txt disallows were not made (host=%s)",
                    len(refused_by_policy), host)  # fmt: skip
    if popups:
        logger.info("browser fetch: %d popup windows were closed (host=%s)", len(popups), host)
    logger.info("browser fetched: host=%s bytes=%d captured=%d", host, len(main.content), len(captured))
    late = next(iter(late_blocks), None)
    return BrowserResult(page=main, captured=tuple(captured), picture=shot, late_block=late)
