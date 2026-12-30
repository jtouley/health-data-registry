"""The browser fetcher, with Playwright replaced by a fake: the same rules as fetch.py, and a block is final."""

from __future__ import annotations

import base64
import hashlib
import inspect
import os
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest

from health_data_registry import browser_fetch as bf
from health_data_registry import crawl
from health_data_registry import dashboard_scan as ds
from health_data_registry import link_finder as lf
from health_data_registry.crawl import REFUSALS
from health_data_registry.fetch import USER_AGENT, FetchRefused, NotInstalled
from health_data_registry.registry import load_registry
from health_data_registry.sitemaps import Pace

HOSTS = frozenset({"dash.example.gov"})
VIEW = "https://dash.example.gov/views/Toy/TB?:embed=y"


@dataclass
class Req:
    url: str
    resource_type: str = "document"
    navigation: bool = True
    parent: Any = None

    def is_navigation_request(self) -> bool:
        return self.navigation

    @property
    def frame(self) -> Any:
        return type("F", (), {"parent_frame": self.parent})()


@dataclass
class Resp:
    url: str
    status: int = 200
    content: bytes = b"<html>ok</html>"
    request: Req = field(default_factory=lambda: Req(VIEW))
    headers: dict[str, str] = field(default_factory=lambda: {"content-type": "text/html"})
    gone: bool = False
    evicted: bool = False  # Playwright can't read it, but a DevTools session with a larger buffer can
    chunks: list[int] = field(default_factory=list)  # the sizes a DevTools session hears as the body arrives

    def body(self) -> bytes:
        if self.evicted:
            raise RuntimeError("Protocol error (Network.getResponseBody): evicted from inspector cache")
        if self.gone:
            raise RuntimeError("Response.body: No resource with given identifier found")
        return self.content


class Route:
    def __init__(self, request: Req, log: list[tuple[str, str]]) -> None:
        self.request, self.log = request, log

    def abort(self) -> None:
        self.log.append(("abort", self.request.url))

    def continue_(self) -> None:
        self.log.append(("continue", self.request.url))


@dataclass
class Script:
    """What the fake page does on goto: requests it makes (routed) and responses it sees."""

    requests: list[Req] = field(default_factory=list)
    responses: list[Resp] = field(default_factory=list)
    goto_error: Exception | None = None
    returns_none: bool = False
    returns: Resp | None = None  # what goto returns when no response has been heard yet
    late: list[Resp] = field(default_factory=list)  # responses that arrive after goto returns
    sockets: int = 0  # WebSockets the page opens
    popups: int = 0  # popup windows the page opens
    failed: list[Req] = field(default_factory=list)  # requests that fail with no answer
    base64_bodies: bool = False  # the DevTools session answers in base64
    download: FakeDownload | None = None
    beside: bool = False  # the page itself stays: goto returns it, and the download starts from the page
    not_shown: bool = False  # goto raises "Download is starting", and a refused file starts no download
    # What Chromium says of the download, one step per wait: (bytes so far, the size stated or 0, state).
    progress: list[tuple[int, int, str]] = field(default_factory=lambda: [(1, 0, "completed")])
    other_download: tuple[int, int, str] | None = None  # a step of another download, heard first
    dom: str = ""  # what page.content() answers: the document after its scripts ran
    launch_error: Exception | None = None  # Chromium does not start
    picture: bytes | None = b"png"  # what a screenshot gives; None: it fails
    frame_texts: list[str | None] = field(default_factory=lambda: ["a footnote", None])
    never_quiet: bool = False
    while_drawn: list[Any] = field(default_factory=list)


@dataclass
class FakeDownload:
    """A Playwright download: Chromium saved the file, and the navigation raised 'Download is starting'."""

    url: str
    content: bytes = b"%PDF-1.4 fake"
    suggested_filename: str = "report.pdf"
    failed: str | None = None
    cancelled: bool = False
    path_written: str | None = None

    def failure(self) -> str | None:
        return self.failed

    def path(self) -> str:
        import tempfile

        fd, name = tempfile.mkstemp(prefix="browser-download-")
        os.write(fd, self.content)
        os.close(fd)
        self.path_written = name
        return name

    def cancel(self) -> None:
        self.cancelled = True


class FakeSocket:
    def __init__(self, record: dict[str, Any]) -> None:
        self.record = record

    def close(self) -> None:
        self.record["sockets_closed"] = self.record.get("sockets_closed", 0) + 1


class FakeSession:
    """A DevTools session: it hears each response, and hands a body back by its request id."""

    def __init__(self, script: Script, record: dict[str, Any]) -> None:
        self.script, self.record = script, record
        self.handlers: dict[str, Callable[[Any], None]] = {}
        self.seen: dict[str, Resp] = {}

    def on(self, event: str, handler: Callable[[Any], None]) -> None:
        assert event in (
            "Fetch.requestPaused",
            "Network.responseReceived",
            "Network.dataReceived",
            "Page.downloadWillBegin",
            "Page.downloadProgress",
        )
        self.handlers[event] = handler

    def tell(self, event: str, said: dict[str, Any]) -> None:
        if event in self.handlers:
            self.handlers[event](said)

    def hear(self, r: Resp) -> None:
        self.seen[f"id{len(self.seen)}"] = r
        request_id = f"id{len(self.seen) - 1}"
        kind = "Document" if r.request.resource_type == "document" else "Fetch"
        said = {"requestId": request_id, "type": kind, "response": {"url": r.url}}
        self.tell("Network.responseReceived", said)
        for size in r.chunks:
            if self.record.get("stopped"):
                return
            if "Network.dataReceived" in self.handlers:
                self.record["chunks_heard"] = self.record.get("chunks_heard", 0) + 1
                self.tell("Network.dataReceived", {"requestId": request_id, "dataLength": size})

    def send(self, method: str, params: dict[str, Any] | None = None) -> Any:
        if params is None:  # Page.enable, and the byte counter's plain Network.enable
            return {}
        if method.startswith("Fetch."):
            self.record.setdefault("redirects", []).append((method, params))
            return {}
        self.record.setdefault("devtools", []).append((method, params))
        if method == "Network.enable":
            return {}
        r = self.seen[params["requestId"]]
        if r.gone:
            raise RuntimeError("No resource with given identifier found")
        coded = self.script.base64_bodies
        body = base64.b64encode(r.content).decode() if coded else r.content.decode("utf-8")
        return {"base64Encoded": coded, "body": body}


class FakePage:
    def __init__(self, script: Script, record: dict[str, Any], context: Any) -> None:
        self.script, self.record, self.context = script, record, context
        self.handler: Callable[[Any], None] = lambda r: None
        self.download_handler: Callable[[Any], None] = lambda d: None
        self.sessions: list[FakeSession] = []
        self.main = False  # the page the load opens, not a popup

    def on(self, event: str, handler: Callable[[Any], None]) -> None:
        # As Playwright does to every handler: a built-in such as list.append refuses it.
        handler._pw_impl_instance_ = self
        if event == "download":
            self.download_handler = handler
            return
        if event == "requestfailed":
            self.failed_handler = handler
            return
        assert event == "response"

        def heard(r: Any) -> None:
            for session in self.sessions:
                session.hear(r)
            handler(r)
            self._still_open()  # a closed page hears nothing more

        self.handler = heard

    def close(self) -> None:
        key = "stopped" if self.main else "popups_closed"
        self.record[key] = self.record.get(key, 0) + 1

    def _still_open(self) -> None:
        if self.record.get("stopped"):
            raise RuntimeError("Target page, context or browser has been closed")

    def _start_download(self, download: FakeDownload | None) -> None:
        """Chromium reports the file's response, then starts a download and goto raises."""
        if download is not None:
            for session in self.sessions:
                session.tell("Page.downloadWillBegin", {"url": download.url, "guid": "file"})
            self.download_handler(download)
        if self.script.not_shown or (download is not None and not self.script.beside):
            raise RuntimeError("Page.goto: Download is starting")

    def goto(self, url: str, *, wait_until: str, timeout: float) -> Any:
        self.record["goto"] = (url, wait_until, timeout)
        for req in self.script.requests:
            self.context.router(Route(req, self.record.setdefault("routes", [])))
        for req in self.script.failed:
            self.failed_handler(req)
        for _ in range(self.script.sockets):
            self.context.socket_router(FakeSocket(self.record))
        for _ in range(self.script.popups):
            self.context.page_handler(FakePage(self.script, self.record, self.context))
        if self.script.goto_error is not None:
            raise self.script.goto_error
        for r in self.script.responses:
            self.handler(r)
        self._start_download(self.script.download)
        if self.script.returns_none:
            return None
        # As Playwright does: goto returns the page's own response, never one of its data requests.
        pages = [
            r
            for r in self.script.responses
            if r.request.resource_type == "document" and r.request.parent is None
        ]
        return self.script.returns or (pages or [None])[-1]

    def content(self) -> str:
        return self.script.dom

    def wait_for_load_state(self, state: str, *, timeout: float) -> None:
        self.record["settled"] = state
        if self.script.never_quiet:
            raise TimeoutError_("Page.wait_for_load_state: Timeout")

    @property
    def frames(self) -> list[Any]:
        def frame(text: str | None) -> Any:
            def inner_text(*, timeout: float) -> str:
                assert timeout > 0
                if text is None:
                    raise RuntimeError("Frame was detached")
                return text

            body = type("Body", (), {"inner_text": staticmethod(inner_text)})()
            return type("Frame", (), {"locator": staticmethod(lambda _selector: body)})()

        return [frame(t) for t in self.script.frame_texts]

    def remove_listener(self, event: str, handler: Callable[[Any], None]) -> None:
        assert event == "response"
        self.handler = lambda r: None

    def screenshot(self, **kw: Any) -> bytes:
        self.record["screenshot"] = kw
        for r in self.script.while_drawn:  # what arrives while the page is pictured
            for session in self.sessions:
                session.hear(r)
            self.handler(r)
        if self.script.picture is None:
            raise RuntimeError("Page.screenshot: the page is gone")
        return self.script.picture

    def wait_for_timeout(self, ms: float) -> None:
        self._still_open()
        self.record["waits"] = self.record.get("waits", 0) + 1
        while self.script.late:
            self.handler(self.script.late.pop(0))
        if self.script.download is not None and self.script.progress:
            steps = [("file", *self.script.progress.pop(0))]
            if self.script.other_download is not None:
                steps.insert(0, ("other", *self.script.other_download))
            for session in self.sessions:
                for guid, got, total, state in steps:
                    session.tell(
                        "Page.downloadProgress",
                        {"guid": guid, "receivedBytes": got, "totalBytes": total, "state": state},
                    )


def fake_playwright(script: Script, record: dict[str, Any]) -> Callable[[], Any]:
    class Context:
        def __init__(self) -> None:
            self.router: Callable[[Any], None] = lambda r: None
            self.socket_router: Callable[[Any], None] = lambda ws: None
            self.page_handler: Callable[[Any], None] = lambda p: None

        def route(self, pattern: str, handler: Callable[[Any], None]) -> None:
            record["route_pattern"] = pattern
            self.router = handler

        def add_init_script(self, script: str) -> None:
            record["init_script"] = script

        def route_web_socket(self, pattern: str, handler: Callable[[Any], None]) -> None:
            record["socket_pattern"] = pattern
            self.socket_router = handler

        def on(self, event: str, handler: Callable[[Any], None]) -> None:
            assert event == "page"
            self.page_handler = handler

        def new_cdp_session(self, page: FakePage) -> FakeSession:
            page.sessions.append(FakeSession(script, record))
            return page.sessions[-1]

        def new_page(self) -> FakePage:
            page = FakePage(script, record, self)
            page.main = True
            self.page_handler(page)  # Playwright announces every new page, the first one too
            return page

    class Browser:
        def new_context(self, **kw: Any) -> Context:
            record["context"] = kw
            return Context()

        def close(self) -> None:
            record["closed"] = True

    class Chromium:
        def launch(self, **kw: Any) -> Browser:
            record["launch"] = kw
            if script.launch_error is not None:
                raise script.launch_error
            return Browser()

    @contextmanager
    def factory() -> Any:
        yield type("PW", (), {"chromium": Chromium()})()

    return factory


def run(script: Script, record: dict[str, Any] | None = None, **kw: Any) -> bf.BrowserResult:
    rec = {} if record is None else record
    kw.setdefault("capture_wait", 0.3)  # the fake's waits are instant: never spin for the real 30 s
    kw.setdefault("resolve", resolver())
    return bf.browser_fetch(VIEW, allowed_hosts=HOSTS, playwright=fake_playwright(script, rec), **kw)


PUBLIC = "93.184.216.34"


def resolver(
    answers: dict[str, list[str]] | None = None, seen: list[str] | None = None
) -> Callable[[str], Any]:
    """fetch.public_addresses with a fake DNS: a private answer is refused exactly as fetch.py refuses it."""
    import ipaddress

    def resolve(host: str) -> list[str]:
        if seen is not None:
            seen.append(host)
        got = (answers or {}).get(host, [PUBLIC])
        if not all(bf._fetch.is_public_address(ipaddress.ip_address(a)) for a in got):
            raise FetchRefused("blocked_address", f"{host} resolves to a private or reserved address")
        return got

    return resolve


DATA = Resp(
    "https://dash.example.gov/vizql/w/Toy/v/TB/bootstrapSession/sessions/ABC",
    content=b"2;{}",
    request=Req("https://dash.example.gov/vizql/w/Toy/v/TB/bootstrapSession/sessions/ABC", "xhr", False),
    headers={"content-type": "text/plain"},
)


def test_page_and_captured_data_come_back_hashed() -> None:
    rec: dict[str, Any] = {}
    got = run(Script(responses=[DATA, Resp(VIEW)]), rec, capture=["/bootstrapSession/"])
    assert got.page.content == b"<html>ok</html>" and got.page.status == 200 and got.page.url == VIEW
    (data,) = got.captured
    assert data.content == b"2;{}" and data.sha256 == hashlib.sha256(b"2;{}").hexdigest()
    assert data.retrieved_at.tzinfo is not None
    assert rec["context"]["user_agent"] == USER_AGENT  # the honest user agent, nothing else
    assert rec["context"]["accept_downloads"] is True and rec["closed"] is True
    assert rec["route_pattern"] == "**/*" and rec["goto"][1] == "domcontentloaded"  # the data answer ends it


def test_uncaptured_responses_are_not_kept() -> None:
    other = Resp(
        "https://dash.example.gov/app.js", request=Req("https://dash.example.gov/app.js", "script", False)
    )
    assert run(Script(responses=[other, DATA, Resp(VIEW)])).captured == ()


def test_requests_to_other_hosts_images_and_workbooks_are_aborted() -> None:
    rec: dict[str, Any] = {}
    reqs = [
        Req("https://dash.example.gov/app.js", "script", False),
        Req("https://cdn.elsewhere.com/x.js", "script", False),
        Req("http://dash.example.gov/plain", "xhr", False),
        Req("https://dash.example.gov/logo.png", "image", False),
        Req("https://dash.example.gov/workbooks/Toy.twbx", "xhr", False),
        Req("https://dash.example.gov/workbooks/Toy.TWB", "xhr", False),
    ]
    run(Script(requests=reqs, responses=[Resp(VIEW)]), rec)
    assert rec["routes"] == [
        ("continue", "https://dash.example.gov/app.js"),
        ("abort", "https://cdn.elsewhere.com/x.js"),
        ("abort", "http://dash.example.gov/plain"),
        ("abort", "https://dash.example.gov/logo.png"),
        ("abort", "https://dash.example.gov/workbooks/Toy.twbx"),
        ("abort", "https://dash.example.gov/workbooks/Toy.TWB"),
    ]


@pytest.mark.parametrize(
    "url", ["http://dash.example.gov/x", "https://elsewhere.gov/x", "https://dash.example.gov:8443/"]
)
def test_the_page_itself_must_be_https_on_a_catalogued_host(url: str) -> None:
    rec: dict[str, Any] = {}
    with pytest.raises(FetchRefused):
        bf.browser_fetch(url, allowed_hosts=HOSTS, playwright=fake_playwright(Script(), rec))
    assert "launch" not in rec  # refused before a browser was started


@pytest.mark.parametrize("status", [401, 403, 407, 429])
def test_a_blocking_status_is_final(status: int) -> None:
    with pytest.raises(FetchRefused) as e:
        run(Script(responses=[Resp(VIEW, status=status)]))
    assert e.value.code == "blocked" and e.value.status == status
    assert "not worked around" in e.value.message


@pytest.mark.parametrize(
    "page",
    [
        b"<html><head><title>Access Denied</title></head><body>Reference&#32;&#35;18.abc</body></html>",
        b"<html><head><title>Just a moment...</title></head></html>",
        b"<script src='https://challenges.cloudflare.com/x.js'></script>",
        b"<html><head><title>Attention Required! | Cloudflare</title></head></html>",
    ],
)
def test_an_edge_challenge_page_is_a_block_even_with_status_200(page: bytes) -> None:
    with pytest.raises(FetchRefused) as e:
        run(Script(responses=[Resp(VIEW, content=page)]))
    assert e.value.code == "blocked"


def test_a_block_before_a_redirect_still_counts() -> None:
    first = Resp(VIEW, status=403, content=b"denied")
    with pytest.raises(FetchRefused) as e:
        run(Script(responses=[first, Resp("https://dash.example.gov/ok")]))
    assert e.value.code == "blocked"


def test_another_error_status_is_an_http_error() -> None:
    with pytest.raises(FetchRefused) as e:
        run(Script(responses=[Resp(VIEW, status=502)]))
    assert e.value.code == "http_error" and e.value.status == 502


def test_no_answer_at_all() -> None:
    with pytest.raises(FetchRefused) as e:
        run(Script(returns_none=True))
    assert e.value.code == "connect_failed"


def test_only_the_main_frame_is_the_page() -> None:
    framed = Resp(
        "https://dash.example.gov/frame", request=Req("https://dash.example.gov/frame", parent=object())
    )
    with pytest.raises(FetchRefused) as e:
        run(Script(responses=[framed]))  # an embedded frame's document is not the page
    assert e.value.code == "connect_failed"


class TimeoutError_(Exception):  # Playwright's TimeoutError is matched by name
    pass


TimeoutError_.__name__ = "TimeoutError"


@pytest.mark.parametrize(
    ("error", "code"), [(TimeoutError_("slow"), "timeout"), (RuntimeError("net::ERR"), "connect_failed")]
)
def test_navigation_errors(error: Exception, code: str) -> None:
    rec: dict[str, Any] = {}
    with pytest.raises(FetchRefused) as e:
        run(Script(goto_error=error), rec)
    assert e.value.code == code and rec["closed"] is True


def test_a_body_that_is_gone_is_kept_empty_not_fatal() -> None:
    got = run(Script(responses=[Resp(VIEW), Resp(DATA.url, content=b"x", request=DATA.request, gone=True)]),
              capture=["/bootstrapSession/"])  # fmt: skip
    assert got.captured[0].content == b""


@pytest.mark.parametrize("coded", [False, True])
def test_a_large_answer_the_browser_dropped_is_read_from_the_larger_buffer(coded: bool) -> None:
    rec: dict[str, Any] = {}
    big = Resp(DATA.url, content='7;{"é":1}'.encode(), request=DATA.request, evicted=True)
    got = run(Script(responses=[Resp(VIEW), big], base64_bodies=coded), rec,
              capture=["/bootstrapSession/"], max_bytes=1000)  # fmt: skip
    assert got.captured[0].content == '7;{"é":1}'.encode()
    enable = {"maxResourceBufferSize": 1000, "maxTotalBufferSize": 2000}
    assert rec["devtools"] == [("Network.enable", enable), ("Network.getResponseBody", {"requestId": "id1"})]


def test_the_larger_buffer_keeps_the_size_limit_and_is_only_for_data_answers() -> None:
    big = Resp(DATA.url, content=b"x" * 11, request=DATA.request, evicted=True)
    with pytest.raises(FetchRefused) as e:
        run(Script(responses=[Resp(VIEW, content=b"ok"), big]), capture=["/bootstrapSession/"], max_bytes=10)
    assert e.value.code == "too_large"
    rec: dict[str, Any] = {}
    run(Script(responses=[Resp(VIEW)]), rec)
    assert "devtools" not in rec


@pytest.mark.parametrize(("asked", "answers"), [(True, 1), (False, 0)])
def test_a_slow_answer_gets_the_whole_timeout_once_it_is_asked_for(
    monkeypatch: pytest.MonkeyPatch, asked: bool, answers: int
) -> None:
    clock = [0.0]
    monkeypatch.setattr(bf.time, "monotonic", lambda: clock[0])

    class SlowPage(FakePage):
        """The answer comes at 60 s: past capture_wait (30 s), within timeout (90 s)."""

        def wait_for_timeout(self, ms: float) -> None:
            clock[0] += 20
            if clock[0] == 60:
                self.handler(DATA)

    monkeypatch.setitem(globals(), "FakePage", SlowPage)
    script = Script(requests=[DATA.request] if asked else [], responses=[Resp(VIEW)])
    got = run(script, capture=["/bootstrapSession/"], capture_wait=30.0, timeout=90.0)
    assert len(got.captured) == answers


def test_data_that_arrives_after_the_page_is_waited_for() -> None:
    rec: dict[str, Any] = {}
    got = run(Script(responses=[Resp(VIEW)], late=[DATA]), rec, capture=["/bootstrapSession/"])
    assert len(got.captured) == 1 and rec["waits"] >= 1


@pytest.mark.parametrize(("timeout", "capture_wait"), [(0.3, 60.0), (60.0, 0.3)])
def test_the_wait_for_data_ends_at_the_shorter_of_the_two_limits(timeout: float, capture_wait: float) -> None:
    rec: dict[str, Any] = {}
    start = time.monotonic()
    got = run(Script(responses=[Resp(VIEW)]), rec, capture=["/bootstrapSession/"], timeout=timeout,
              capture_wait=capture_wait)  # fmt: skip
    assert got.captured == () and rec["waits"] >= 1 and time.monotonic() - start < 10


def test_no_wait_when_nothing_is_captured() -> None:
    rec: dict[str, Any] = {}
    run(Script(responses=[Resp(VIEW)]), rec)
    assert "waits" not in rec


@pytest.mark.parametrize("which", ["page", "data"])
def test_oversized_bodies_are_refused(which: str) -> None:
    big = b"x" * 50
    responses = [
        Resp(VIEW, content=big if which == "page" else b"ok"),
        Resp(DATA.url, content=big, request=DATA.request),
    ]
    with pytest.raises(FetchRefused) as e:
        run(Script(responses=responses), capture=["/bootstrapSession/"], max_bytes=10)
    assert e.value.code == "too_large"


@pytest.mark.parametrize("kw", [{"max_bytes": 0}, {"timeout": 0}])
def test_non_positive_limits(kw: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        run(Script(), **kw)


def test_the_operators_egress_proxy_is_used_when_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HDR_HTTPS_PROXY", "http://127.0.0.1:3128")
    rec: dict[str, Any] = {}
    run(Script(responses=[Resp(VIEW)]), rec)
    assert _but_env(rec) == {"proxy": {"server": "http://127.0.0.1:3128"}}
    monkeypatch.delenv("HDR_HTTPS_PROXY")
    rec2: dict[str, Any] = {}
    run(Script(responses=[Resp(VIEW)]), rec2)
    # without a proxy, Chromium connects to the page's host only at the address checked here, and with one allowed
    # host no other name resolves, so a redirect elsewhere is never requested
    assert _but_env(rec2) == {
        "args": [f"--host-resolver-rules=MAP dash.example.gov {PUBLIC},MAP * ~NOTFOUND"]
    }


def test_a_page_allowed_a_second_host_still_resolves_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HDR_HTTPS_PROXY", raising=False)
    rec: dict[str, Any] = {}
    hosts = HOSTS | {"data.example.gov"}
    bf.browser_fetch(VIEW, allowed_hosts=hosts, resolve=resolver(), capture_wait=0.3,
                     playwright=fake_playwright(Script(responses=[Resp(VIEW)]), rec))  # fmt: skip
    assert _but_env(rec) == {"args": [f"--host-resolver-rules=MAP dash.example.gov {PUBLIC}"]}


def test_only_host_lets_no_other_name_resolve(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HDR_HTTPS_PROXY", raising=False)
    rec: dict[str, Any] = {}
    run(Script(responses=[Resp(VIEW)]), rec, only_host=True)
    assert _but_env(rec) == {"args": [f"--host-resolver-rules=MAP dash.example.gov {PUBLIC},MAP * ~NOTFOUND"]}


def test_only_host_is_refused_under_an_egress_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HDR_HTTPS_PROXY", "http://127.0.0.1:3128")
    with pytest.raises(FetchRefused) as e:
        run(Script(responses=[Resp(VIEW)]), {}, only_host=True)
    assert e.value.code == "only_host_unavailable"


def _but_env(rec: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in rec["launch"].items() if k != "env"}


def test_the_browser_never_gets_a_server_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HDR_PRIVATE_HF_TOKEN", "HDR_SIGNING_KEY"):
        monkeypatch.setenv(name, "synthetic")
    monkeypatch.setenv("PATH", "/usr/bin")
    rec: dict[str, Any] = {}
    run(Script(responses=[Resp(VIEW)]), rec)
    env = rec["launch"]["env"]
    assert env["PATH"] == "/usr/bin" and not [k for k in env if k.startswith("HDR_")]


@pytest.mark.parametrize(
    ("status", "body", "blocked"),
    [
        (200, b"<html>fine</html>", False),
        (403, b"", True),
        (200, b"x" * 300_000 + b"<title>Access Denied</title>", False),
    ],
)
def test_is_blocked(status: int, body: bytes, blocked: bool) -> None:
    assert bf.is_blocked(status, body) is blocked


def test_the_challenge_scan_reads_exactly_the_first_200000_bytes() -> None:
    title = b"<title>Access Denied</title>"
    assert bf.is_blocked(200, b"x" * (200_000 - len(title)) + title) is True
    assert bf.is_blocked(200, b"x" * (200_001 - len(title)) + title) is False


def test_the_browser_context_and_navigation_are_exactly_as_documented() -> None:
    rec: dict[str, Any] = {}
    run(Script(responses=[Resp(VIEW)]), rec, timeout=12.5)
    assert rec["context"] == {
        "user_agent": USER_AGENT, "accept_downloads": True, "service_workers": "block", "locale": "en-US"
    }  # fmt: skip
    assert rec["goto"] == (VIEW, "networkidle", 12_500)


def test_each_kept_answer_carries_its_own_address_and_type() -> None:
    got = run(
        Script(responses=[DATA, Resp(VIEW + "&x=1", request=Req(VIEW))]), capture=["/bootstrapSession/"]
    )
    assert got.page.url == VIEW and got.page.final_url == VIEW + "&x=1"
    assert got.page.content_type == "text/html"
    (data,) = got.captured
    assert data.url == data.final_url == DATA.url and data.content_type == "text/plain"


def test_a_body_of_exactly_the_limit_is_kept_and_a_limit_of_one_is_allowed() -> None:
    got = run(Script(responses=[Resp(VIEW, content=b"0123456789")]), max_bytes=10)
    assert got.page.content == b"0123456789"
    assert run(Script(responses=[Resp(VIEW, content=b"x")]), max_bytes=1).page.content == b"x"
    with pytest.raises(ValueError, match="max_bytes and timeout must be positive"):
        run(Script(), max_bytes=0)


def test_refusals_name_the_host_in_plain_words() -> None:
    with pytest.raises(FetchRefused, match="dash.example.gov took too long"):
        run(Script(goto_error=TimeoutError_("slow")))
    with pytest.raises(FetchRefused, match="could not load the page from dash.example.gov"):
        run(Script(goto_error=RuntimeError("net::ERR")))
    with pytest.raises(FetchRefused, match="A response from dash.example.gov is larger"):
        run(Script(responses=[Resp(VIEW, content=b"x" * 20)]), max_bytes=10)
    with pytest.raises(FetchRefused, match="no answer from dash.example.gov"):
        run(Script(returns_none=True))
    with pytest.raises(FetchRefused, match="answered with status 502"):
        run(Script(responses=[Resp(VIEW, status=502)]))
    with pytest.raises(FetchRefused, match="dash.example.gov refused .* not worked around"):
        run(Script(responses=[Resp(VIEW, status=403)]))


def test_a_blocking_status_on_the_final_page_is_a_block_whatever_its_body() -> None:
    with pytest.raises(FetchRefused) as e:
        run(Script(responses=[Resp(VIEW, status=429, content=b"<html>ok</html>")]))
    assert e.value.code == "blocked" and e.value.status == 429


def test_what_was_fetched_and_what_was_not_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("INFO", logger="health_data_registry.browser_fetch")
    reqs = [
        Req("https://cdn.elsewhere.com/x.js", "script", False),
        Req("https://dash.example.gov/a.png", "image"),
    ]
    gone = Resp(DATA.url, request=DATA.request, gone=True)
    run(Script(requests=reqs, responses=[gone, Resp(VIEW)]), capture=["/bootstrapSession/"])
    msgs = [r.getMessage() for r in caplog.records]
    assert "browser fetch: a response from dash.example.gov had no readable body" in msgs
    assert "browser fetch: 1 requests to other hosts were not made (host=dash.example.gov)" in msgs
    assert "browser fetched: host=dash.example.gov bytes=15 captured=1" in msgs


def test_the_wait_stops_as_soon_as_the_data_arrive() -> None:
    rec: dict[str, Any] = {}
    run(Script(responses=[Resp(VIEW)], late=[DATA]), rec, capture=["/bootstrapSession/"], capture_wait=60.0)
    assert rec["waits"] == 1


# ----------------------------------------------------------- addresses, redirects, sockets, popups (PR 19 review)


def test_the_page_host_must_resolve_to_a_public_address_before_a_browser_starts() -> None:
    rec: dict[str, Any] = {}
    for bad in (["169.254.169.254"], ["127.0.0.1"], ["10.0.0.5"], [PUBLIC, "192.168.1.1"]):
        with pytest.raises(FetchRefused) as e:
            run(Script(responses=[Resp(VIEW)]), rec, resolve=resolver({"dash.example.gov": bad}))
        assert e.value.code == "blocked_address"
    assert "launch" not in rec


def test_each_request_host_is_resolved_and_a_private_one_is_aborted() -> None:
    rec: dict[str, Any] = {}
    seen: list[str] = []
    hosts = frozenset({"dash.example.gov", "cdn.example.gov"})
    reqs = [
        Req("https://cdn.example.gov/a.js", "script", False),
        Req("https://cdn.example.gov/b.js", "script", False),
        Req("https://dash.example.gov/c.js", "script", False),
    ]
    script = Script(requests=reqs, responses=[Resp(VIEW)])
    bf.browser_fetch(VIEW, allowed_hosts=hosts, playwright=fake_playwright(script, rec), capture_wait=0.3,
                     resolve=resolver({"cdn.example.gov": ["10.1.2.3"]}, seen))  # fmt: skip
    assert rec["routes"] == [
        ("abort", "https://cdn.example.gov/a.js"),
        ("abort", "https://cdn.example.gov/b.js"),
        ("continue", "https://dash.example.gov/c.js"),
    ]
    assert seen == ["dash.example.gov", "cdn.example.gov"]  # each host resolved once per fetch


def test_robots_policy_can_refuse_same_host_requests() -> None:
    rec: dict[str, Any] = {}
    reqs = [Req("https://dash.example.gov/vizql/x", "xhr", False),
            Req("https://dash.example.gov/ok.js", "script", False)]  # fmt: skip
    run(Script(requests=reqs, responses=[Resp(VIEW)]), rec, allow=lambda u: "/vizql/" not in u)
    assert rec["routes"] == [
        ("abort", "https://dash.example.gov/vizql/x"),
        ("continue", "https://dash.example.gov/ok.js"),
    ]


class Hop:
    def __init__(self, url: str, before: Any = None) -> None:
        self.url, self.redirected_from = url, before


@pytest.mark.parametrize("first", ["https://evil.example.com/landing", "http://dash.example.gov/insecure"])
def test_a_redirect_chain_through_a_disallowed_address_refuses_the_load(first: str) -> None:
    # The document's request was redirected: route() never saw the first hop, so it is checked after the load.
    req = Req(VIEW)
    req.redirected_from = Hop("https://dash.example.gov/start", Hop(first))  # type: ignore[attr-defined]
    with pytest.raises(FetchRefused) as e:
        run(Script(responses=[Resp(VIEW, request=req)]))
    assert e.value.code == "redirect_refused" and "outside the catalogued publisher hosts" in e.value.message


def test_a_captured_answer_from_another_host_refuses_the_load() -> None:
    elsewhere = "https://evil.example.com/vizql/bootstrapSession/sessions/1"
    stray = Resp(elsewhere, content=b"2;{}", request=Req(elsewhere, "xhr", False))
    with pytest.raises(FetchRefused) as e:
        run(Script(responses=[stray, Resp(VIEW)]), capture=["/bootstrapSession/"])
    assert e.value.code == "redirect_refused"


def test_a_final_page_on_a_private_address_refuses_the_load() -> None:
    hosts = frozenset({"dash.example.gov", "inner.example.gov"})
    inner = "https://inner.example.gov/x"
    script = Script(responses=[Resp(inner, request=Req(inner))])
    with pytest.raises(FetchRefused) as e:
        bf.browser_fetch(VIEW, allowed_hosts=hosts, capture_wait=0.3, playwright=fake_playwright(script, {}),
                         resolve=resolver({"inner.example.gov": ["127.0.0.1"]}))  # fmt: skip
    assert e.value.code == "redirect_refused"


def test_a_same_host_redirect_chain_is_fine() -> None:
    req = Req(VIEW)
    req.redirected_from = Hop("https://dash.example.gov/views/Toy/TB")  # type: ignore[attr-defined]
    assert run(Script(responses=[Resp(VIEW, request=req)])).page.status == 200


def test_websockets_are_closed_and_popups_are_closed(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("INFO", logger="health_data_registry.browser_fetch")
    rec: dict[str, Any] = {}
    run(Script(responses=[Resp(VIEW)], sockets=2, popups=1), rec)
    assert rec["socket_pattern"] == "**/*" and rec["sockets_closed"] == 2
    assert rec["popups_closed"] == 1  # the page itself is never closed as a popup
    assert "browser fetch: 1 popup windows were closed (host=dash.example.gov)" in caplog.messages


def test_requests_robots_refused_are_logged(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("INFO", logger="health_data_registry.browser_fetch")
    reqs = [Req("https://dash.example.gov/vizql/x", "xhr", False)]
    run(Script(requests=reqs, responses=[Resp(VIEW)]), allow=lambda u: False)
    assert (
        "browser fetch: 1 requests robots.txt disallows were not made (host=dash.example.gov)"
        in caplog.messages
    )


def test_ipv6_addresses_are_pinned_in_brackets() -> None:
    assert bf._pin_rule("h.example.gov", "2606:2800:220:1::1") == "MAP h.example.gov [2606:2800:220:1::1]"
    assert bf._pin_rule("h.example.gov", "93.184.216.34") == "MAP h.example.gov 93.184.216.34"


def test_host_of_a_malformed_url_is_empty() -> None:
    assert bf._host("https://[::1") == "" and bf._host("https://Dash.Example.gov/x") == "dash.example.gov"


def test_subresource_redirect_refuses_and_names_stray_host() -> None:
    sub_req = Req("https://evil.example/leak.js", "script", False)
    sub_req.redirected_from = Hop("https://dash.example.gov/app.js")  # type: ignore[attr-defined]
    script = Script(
        responses=[Resp(VIEW), Resp("https://evil.example/leak.js", content=b"1", request=sub_req)]
    )
    with pytest.raises(FetchRefused) as exc:
        run(script)
    assert exc.value.code == "redirect_refused"
    assert "evil.example" in str(exc.value)


def test_content_length_checked_before_body_and_huge_digits_refused() -> None:
    calls = 0

    class CountingResp(Resp):
        def body(self) -> bytes:
            nonlocal calls
            calls += 1
            return super().body()

    doc = CountingResp(
        VIEW, content=b"x" * 200, headers={"content-type": "text/html", "content-length": "999999999"}
    )
    with pytest.raises(FetchRefused) as exc:
        bf.browser_fetch(
            VIEW,
            allowed_hosts=HOSTS,
            max_bytes=1024,
            playwright=fake_playwright(Script(responses=[doc]), {}),
            resolve=resolver(),
        )
    assert exc.value.code == "too_large" and calls == 0
    assert bf._content_length_too_large({"content-length": "9" * 5000}, 1024) is True


PDF = "https://dash.example.gov/files/report.pdf"


def _pdf_response(url: str = PDF, *, status: int = 200, gone: bool = True) -> Resp:
    """Chromium's document response for a PDF: the body is gone once the download starts."""
    return Resp(
        url,
        status=status,
        content=b"",
        request=Req(url),
        headers={"content-type": "application/pdf"},
        gone=gone,
    )


def test_a_pdf_download_is_kept_as_the_page() -> None:
    rec: dict[str, Any] = {}
    download = FakeDownload(PDF, content=b"%PDF-1.4 tables")
    got = bf.browser_fetch(
        PDF,
        allowed_hosts=HOSTS,
        playwright=fake_playwright(Script(responses=[_pdf_response()], download=download), rec),
        resolve=resolver(),
    )
    assert got.page.content == b"%PDF-1.4 tables"
    assert got.page.sha256 == hashlib.sha256(b"%PDF-1.4 tables").hexdigest()
    assert got.page.final_url == PDF and got.page.status == 200
    assert got.page.content_type == "application/pdf"
    assert rec["context"]["accept_downloads"] is True
    assert rec["context"]["user_agent"] == USER_AGENT


def test_a_download_over_the_byte_cap_is_refused() -> None:
    download = FakeDownload(PDF, content=b"%PDF" + b"x" * 50)
    with pytest.raises(FetchRefused) as e:
        bf.browser_fetch(
            PDF,
            allowed_hosts=HOSTS,
            max_bytes=10,
            playwright=fake_playwright(Script(responses=[_pdf_response()], download=download), {}),
            resolve=resolver(),
        )
    assert e.value.code == "too_large"


@pytest.mark.parametrize(
    ("progress", "code"),
    [
        (
            [(4, 0, "inProgress"), (40, 0, "inProgress")],
            "too_large",
        ),  # no size stated: stopped once past the cap
        ([(0, 40, "inProgress")], "too_large"),  # a stated size over the cap stops it before it arrives
        ([(4, 9, "inProgress")], "timeout"),  # it never ends
    ],
)
def test_a_download_too_large_or_too_slow_is_stopped_part_way(
    progress: list[tuple[int, int, str]], code: str
) -> None:
    download = FakeDownload(PDF)
    with pytest.raises(FetchRefused) as e:
        bf.browser_fetch(
            PDF,
            allowed_hosts=HOSTS,
            max_bytes=10,
            timeout=0.05,
            playwright=fake_playwright(
                Script(responses=[_pdf_response()], download=download, progress=progress), {}
            ),
            resolve=resolver(),
        )
    assert e.value.code == code
    assert download.cancelled is True and download.path_written is None  # never waited for, never read


def test_a_download_redirected_to_a_host_that_is_not_allowed_is_refused() -> None:
    foreign = "https://cdn.elsewhere.com/report.pdf"
    hop = Resp(PDF, status=302, content=b"", request=Req(PDF), headers={}, gone=True)
    landed = _pdf_response(foreign)
    landed.request.redirected_from = Req(PDF)  # type: ignore[attr-defined]
    download = FakeDownload(foreign, content=b"%PDF-1.4 tables")
    with pytest.raises(FetchRefused) as e:
        bf.browser_fetch(
            PDF,
            allowed_hosts=HOSTS,
            playwright=fake_playwright(Script(responses=[hop, landed], download=download), {}),
            resolve=resolver(),
        )
    assert e.value.code == "redirect_refused"
    assert download.cancelled is True


def test_a_web_page_sent_instead_of_a_pdf_comes_back_as_that_page() -> None:
    page = b"<html><body>the report is not posted here</body></html>"
    got = bf.browser_fetch(
        PDF,
        allowed_hosts=HOSTS,
        playwright=fake_playwright(Script(responses=[Resp(PDF, content=page, request=Req(PDF))]), {}),
        resolve=resolver(),
    )
    assert got.page.content == page and got.page.status == 200
    assert not got.page.content.startswith(b"%PDF")


def test_a_challenge_page_saved_as_a_download_is_still_a_block() -> None:
    download = FakeDownload(
        PDF,
        content=b"<html><head><title>Access Denied</title></head><body>Reference&#32;&#35;18</body></html>",
    )
    with pytest.raises(FetchRefused) as e:
        bf.browser_fetch(
            PDF,
            allowed_hosts=HOSTS,
            playwright=fake_playwright(Script(responses=[_pdf_response()], download=download), {}),
            resolve=resolver(),
        )
    assert e.value.code == "blocked"


def test_a_403_page_for_a_pdf_url_is_final() -> None:
    with pytest.raises(FetchRefused) as e:
        bf.browser_fetch(
            PDF,
            allowed_hosts=HOSTS,
            playwright=fake_playwright(
                Script(responses=[Resp(PDF, status=403, content=b"denied", request=Req(PDF))]), {}
            ),
            resolve=resolver(),
        )
    assert e.value.code == "blocked" and e.value.status == 403


def _read_file(script: Script, **kw: Any) -> bf.BrowserResult:
    return bf.browser_fetch(
        PDF, allowed_hosts=HOSTS, playwright=fake_playwright(script, {}), resolve=resolver(), **kw
    )


@pytest.mark.parametrize(
    ("status", "code", "final"),
    [(401, "blocked", True), (403, "blocked", True), (429, "blocked", True), (404, "http_error", False)],
)
def test_a_file_the_host_refuses_keeps_its_status(status: int, code: str, final: bool) -> None:
    """Chromium reports the answer and says a download is starting, but starts none for a refused file."""
    with pytest.raises(FetchRefused) as e:
        _read_file(Script(responses=[_pdf_response(status=status)], not_shown=True))
    assert (e.value.code, e.value.status, e.value.final) == (code, status, final)


def test_a_page_that_asks_too_often_is_not_final() -> None:
    with pytest.raises(FetchRefused) as e:
        run(Script(responses=[Resp(VIEW, status=429)]))
    assert e.value.status == 429 and not e.value.final


def test_a_page_that_goes_on_to_a_file_gives_the_file() -> None:
    shown = Resp(PDF, content=b"<html>one moment</html>", request=Req(PDF))
    download = FakeDownload(PDF, content=b"%PDF-1.4 tables")
    got = _read_file(Script(responses=[shown, _pdf_response()], download=download, beside=True))
    assert got.page.content == b"%PDF-1.4 tables" and not download.cancelled


def test_a_page_with_nothing_in_it_is_never_a_success() -> None:
    with pytest.raises(FetchRefused) as e:
        _read_file(Script(responses=[_pdf_response()]), timeout=0.05)
    assert e.value.code == "connect_failed"


def test_a_file_beside_the_page_never_ends_the_wait_for_its_data() -> None:
    data = "https://dash.example.gov/bootstrapSession/1"
    download = FakeDownload("https://dash.example.gov/guide.pdf")
    got = run(
        Script(
            requests=[Req(data, "xhr")],
            responses=[Resp(VIEW)],
            late=[Resp(data, content=b"rows", request=Req(data, "xhr"))],
            download=download,
            beside=True,
        ),
        capture=["/bootstrapSession/"],
    )
    assert [c.content for c in got.captured] == [b"rows"] and download.cancelled


def test_another_download_never_counts_for_the_file_s_size_or_end() -> None:
    got = _read_file(
        Script(
            responses=[_pdf_response()],
            download=FakeDownload(PDF, content=b"%PDF-1.4"),
            other_download=(900, 900, "completed"),
            progress=[(1, 0, "inProgress"), (8, 0, "completed")],
        ),
        max_bytes=100,
    )
    assert got.page.content == b"%PDF-1.4"


def test_a_large_page_is_waited_for_before_the_browser_closes() -> None:
    # michigan.gov's 2.4 MB sitemap: goto returns while the page's bytes are still being handed over.
    page = Resp(VIEW, content=b"<urlset/>")
    got = run(Script(late=[page], returns=page))
    assert got.page.content == b"<urlset/>"


def test_a_workbook_download_is_refused() -> None:
    download = FakeDownload(
        "https://dash.example.gov/workbooks/Toy.twbx", suggested_filename="Toy.twbx", content=b"PK"
    )
    with pytest.raises(FetchRefused) as e:
        bf.browser_fetch(
            "https://dash.example.gov/workbooks/Toy.twbx",
            allowed_hosts=HOSTS,
            playwright=fake_playwright(Script(download=download), {}),
            resolve=resolver(),
        )
    assert e.value.code == "connect_failed"
    assert download.cancelled is True


def test_proxy_env_validated_and_ipv6_brackets_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HDR_HTTPS_PROXY", "http://user:pass@proxy.internal:8080")
    with pytest.raises(FetchRefused) as exc:
        run(Script(responses=[Resp(VIEW)]))
    assert exc.value.code == "proxy_config"
    monkeypatch.setenv("HDR_HTTPS_PROXY", "http://[::1]:3128")
    rec: dict[str, Any] = {}
    run(Script(responses=[Resp(VIEW)]), rec)
    assert rec["launch"]["proxy"]["server"] == "http://[::1]:3128"


@pytest.mark.parametrize(("load", "given_up_at"), [(60.0, 90.0), (100.0, 100.0)])
def test_the_load_and_the_wait_for_data_share_one_budget(
    monkeypatch: pytest.MonkeyPatch, load: float, given_up_at: float
) -> None:
    clock = [0.0]
    monkeypatch.setattr(bf.time, "monotonic", lambda: clock[0])

    class SlowLoad(FakePage):
        def goto(self, url: str, *, wait_until: str, timeout: float) -> Any:
            clock[0] += load
            return super().goto(url, wait_until=wait_until, timeout=timeout)

        def wait_for_timeout(self, ms: float) -> None:
            clock[0] += ms / 1000

    monkeypatch.setitem(globals(), "FakePage", SlowLoad)
    got = run(
        Script(requests=[DATA.request], responses=[Resp(VIEW)]), capture=["/bootstrapSession/"], timeout=90.0
    )
    assert got.captured == () and clock[0] == pytest.approx(given_up_at)


def test_a_data_request_that_failed_is_not_waited_on_for_the_whole_budget() -> None:
    rec: dict[str, Any] = {}
    start = time.monotonic()
    script = Script(requests=[DATA.request], responses=[Resp(VIEW)], failed=[DATA.request])
    run(script, rec, capture=["/bootstrapSession/"], capture_wait=0.3, timeout=60.0)
    assert time.monotonic() - start < 10


def test_a_dropped_answer_from_an_address_asked_twice_is_never_read_as_the_first() -> None:
    first = Resp(DATA.url, content=b"first", request=DATA.request, evicted=True)
    second = Resp(DATA.url, content=b"second", request=DATA.request)

    class Early(FakeSession):
        """Both answers are heard before the first one's body is read."""

        def on(self, event: str, handler: Callable[[Any], None]) -> None:
            super().on(event, handler)
            if event == "Network.responseReceived":
                self.seen["x"] = second
                handler({"requestId": "x", "response": {"url": second.url}})

    with pytest.MonkeyPatch.context() as m:
        m.setitem(globals(), "FakeSession", Early)
        got = run(Script(responses=[Resp(VIEW), first]), capture=["/bootstrapSession/"])
    assert [c.content for c in got.captured] == [b""]


def test_rendered_returns_the_document_after_its_scripts_ran() -> None:
    shown = '<html><body><a href="https://dash.example.gov/views/Toy/TB">added by a script</a></body></html>'
    got = run(Script(responses=[Resp(VIEW)], dom=shown), rendered=True)
    assert (
        got.page.content == shown.encode() and got.page.sha256 == hashlib.sha256(shown.encode()).hexdigest()
    )


@pytest.mark.parametrize(
    ("dom", "limit", "code"),
    [("<title>Just a moment...</title>", 1000, "blocked"), ("x" * 2000, 1000, "too_large")],
)
def test_a_rendered_challenge_or_oversized_document_is_refused(dom: str, limit: int, code: str) -> None:
    with pytest.raises(FetchRefused) as e:
        run(Script(responses=[Resp(VIEW)], dom=dom), rendered=True, max_bytes=limit)
    assert e.value.code == code


def test_a_browser_that_will_not_start_is_refused_in_plain_words() -> None:
    raw = RuntimeError("BrowserType.launch: Executable doesn't exist. Please run playwright install")
    with pytest.raises(FetchRefused) as e:
        run(Script(launch_error=raw))
    assert e.value.code == "browser_unavailable" and e.value.__cause__ is raw
    assert "maintains this installation" in e.value.message
    assert "playwright install" not in e.value.message and "Executable" not in e.value.message


CHALLENGE = b"<html><title>Just a moment...</title></html>"
CAPTURE = ["/bootstrapSession/"]


@pytest.mark.parametrize(
    ("status", "body"), [(200, CHALLENGE), (401, b"no"), (403, b""), (407, b"proxy"), (429, b"slow down")]
)
def test_a_block_in_a_captured_answer_refuses_the_whole_load(status: int, body: bytes) -> None:
    data = Resp(DATA.url, status=status, content=body, request=DATA.request)
    with pytest.raises(FetchRefused) as e:
        run(Script(responses=[Resp(VIEW), data]), capture=CAPTURE)
    assert (e.value.code, e.value.status, e.value.final) == ("blocked", status, False)


def test_a_redirect_on_the_captured_path_is_not_a_refusal() -> None:
    hop = Resp(DATA.url + "?old", status=302, request=DATA.request, gone=True)
    got = run(Script(responses=[Resp(VIEW), hop, DATA]), capture=CAPTURE)
    assert [c.status for c in got.captured] == [302, 200]


def test_a_captured_challenge_blocks_the_host_for_the_run() -> None:
    view = "https://codtableau.detroitmi.gov/t/DHD/views/CityofDetroit-MeaslesDashboard/Cases"
    host = "codtableau.detroitmi.gov"
    answer = f"https://{host}/x/bootstrapSession/1"
    data = Resp(answer, content=CHALLENGE, request=Req(answer, "xhr", False))
    loads: list[str] = []

    def browser(url: str, **kw: Any) -> bf.BrowserResult:
        loads.append(url)
        script = Script(responses=[Resp(url, request=Req(url)), data])
        return bf.browser_fetch(
            url, allowed_hosts=frozenset({host}), capture=kw["capture"],
            playwright=fake_playwright(script, {}), resolve=resolver(),
        )  # fmt: skip

    get = crawl.fetcher(load_registry(), None, robots=False, browser=browser, sleep=lambda s: None)
    for _ in range(2):
        with pytest.raises(FetchRefused) as e:
            get(view)
        assert e.value.code == "blocked"
    assert loads == [view]


@pytest.mark.parametrize("which", ["page", "data"])
def test_a_body_over_the_cap_stops_the_load_part_way(which: str) -> None:
    rec: dict[str, Any] = {}
    big = [40, 40, 40, 40]
    responses = [
        Resp(VIEW, content=b"ok", chunks=big if which == "page" else []),
        Resp(DATA.url, content=b"x", request=DATA.request, chunks=big if which == "data" else []),
    ]
    with pytest.raises(FetchRefused) as e:
        run(Script(responses=responses), rec, capture=CAPTURE, max_bytes=100)
    assert e.value.code == "too_large"
    assert rec["stopped"] == 1 and rec["chunks_heard"] == 3 and rec["closed"] is True


def test_the_bodies_of_one_load_together_have_a_cap_as_they_arrive() -> None:
    data = [Resp(f"{DATA.url}{n}", content=b"x", request=DATA.request, chunks=[90]) for n in range(3)]
    assert len(run(Script(responses=[Resp(VIEW), *data[:2]]), capture=CAPTURE, max_bytes=100).captured) == 2
    rec: dict[str, Any] = {}
    with pytest.raises(FetchRefused) as e:
        run(Script(responses=[Resp(VIEW), *data]), rec, capture=CAPTURE, max_bytes=100)
    assert e.value.code == "too_large" and rec["stopped"] == 1


def test_the_total_cap_also_counts_the_bodies_read() -> None:
    data = [Resp(f"{DATA.url}{n}", content=b"x" * 9, request=DATA.request) for n in range(2)]
    with pytest.raises(FetchRefused) as e:
        run(Script(responses=[Resp(VIEW, content=b"ok"), *data]), capture=CAPTURE, max_bytes=9)
    assert e.value.code == "too_large"


def test_an_answer_that_is_not_kept_is_not_counted() -> None:
    other = Resp(DATA.url, content=b"x", request=DATA.request, chunks=[500])
    assert run(Script(responses=[Resp(VIEW), other]), max_bytes=100).page.content


def test_a_block_outranks_the_size_cap() -> None:
    refused = Resp(DATA.url + "a", status=403, content=b"no", request=DATA.request)
    big = Resp(DATA.url + "b", content=b"x", request=DATA.request, chunks=[500])
    with pytest.raises(FetchRefused) as e:
        run(Script(responses=[Resp(VIEW), refused, big]), capture=CAPTURE, max_bytes=100)
    assert e.value.code == "blocked"


@pytest.mark.parametrize("status", [403, 429])
@pytest.mark.parametrize("case", ["page over", "page length", "page beside big data", "data over"])
def test_a_block_is_a_block_at_any_size(status: int, case: str) -> None:
    """Told as too large, the host would be asked again."""
    page, data = Resp(VIEW), Resp(DATA.url, content=b"x" * 50, request=DATA.request)
    if case == "data over":
        data.status = status
    else:
        page.status = status
        page.content = b"x" * 50 if case == "page over" else b"no"
    if case == "page length":
        page.headers = {"content-type": "text/html", "content-length": "999"}
    with pytest.raises(FetchRefused) as e:
        run(Script(responses=[page, data]), capture=CAPTURE, max_bytes=40)
    assert (e.value.code, e.value.status) == ("blocked", status)


def test_an_uninstalled_run_opens_no_page(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("health_data_registry.fetch.__version__", "0+unknown")
    rec: dict[str, Any] = {}
    with pytest.raises(NotInstalled, match="uv sync"):
        run(Script(responses=[Resp(VIEW)]), rec)
    assert "launch" not in rec


@pytest.mark.parametrize("fails", [True, False])
def test_a_redirect_off_the_allowed_hosts_is_named_even_when_it_is_never_requested(fails: bool) -> None:
    """With nothing else resolving, the 302 is all that is ever heard of where it pointed."""
    hop = Resp(VIEW, status=302, headers={"location": "https://elsewhere.example.com/x"})
    error = RuntimeError("net::ERR_NAME_NOT_RESOLVED") if fails else None

    class Heard(FakePage):
        def goto(self, url: str, *, wait_until: str, timeout: float) -> Any:
            self.handler(hop)
            if fails:
                raise error or RuntimeError
            return super().goto(url, wait_until=wait_until, timeout=timeout)

    with pytest.MonkeyPatch.context() as mp, pytest.raises(FetchRefused) as e:
        mp.setitem(globals(), "FakePage", Heard)
        run(Script(responses=[Resp(VIEW)]))
    named = str(e.value).partition("(")[2].partition(")")[0]
    assert e.value.code == "redirect_refused" and named == "elsewhere.example.com"


def test_a_redirect_within_the_allowed_host_is_followed() -> None:
    hop = Resp(VIEW, status=302, headers={"location": "/moved"})
    assert run(Script(responses=[hop, Resp(VIEW)])).page.status == 200


ELSEWHERE = "https://cdn.elsewhere.com/pixel.png"


@pytest.mark.parametrize("never_quiet", [False, True])
def test_a_picture_is_of_the_same_load_with_the_pages_text_and_images(
    never_quiet: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HDR_HTTPS_PROXY", raising=False)
    rec: dict[str, Any] = {}
    image = Req("https://dash.example.gov/tile.png", "image", False)
    script = Script(responses=[DATA, Resp(VIEW)], requests=[image], never_quiet=never_quiet)
    got = run(script, rec, capture=["/bootstrapSession/"], picture=True)
    assert got.picture is not None and got.picture.png == b"png" and got.picture.text == "a footnote"
    assert got.captured and rec["goto"][0] == VIEW and rec["screenshot"]["full_page"] is True
    assert rec["screenshot"]["clip"]["height"] == bf.PICTURE_HEIGHT
    assert rec["routes"] == [("continue", image.url)] and rec["context"]["device_scale_factor"] == 2


def test_images_stay_unloaded_where_another_name_would_resolve(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HDR_HTTPS_PROXY", "http://proxy.example.gov:3128")
    rec: dict[str, Any] = {}
    image = Req("https://dash.example.gov/tile.png", "image", False)
    run(Script(responses=[DATA, Resp(VIEW)], requests=[image]), rec, capture=["/b/"], picture=True)
    assert rec["routes"] == [("abort", image.url)]


def test_no_picture_is_taken_unless_asked_and_a_failed_one_keeps_the_data() -> None:
    rec: dict[str, Any] = {}
    assert run(Script(responses=[DATA, Resp(VIEW)]), rec, capture=["/bootstrapSession/"]).picture is None
    assert "screenshot" not in rec and "device_scale_factor" not in rec["context"]
    failed = run(
        Script(responses=[DATA, Resp(VIEW)], picture=None), capture=["/bootstrapSession/"], picture=True
    )
    assert failed.picture is None and failed.captured


def test_an_oversized_picture_is_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bf, "PICTURE_MAX_BYTES", 2)
    got = run(Script(responses=[DATA, Resp(VIEW)]), capture=["/bootstrapSession/"], picture=True)
    assert got.picture is None and got.captured


@pytest.mark.parametrize("status", [200, 403])
def test_nothing_that_arrives_while_the_page_is_drawn_changes_or_refuses_the_load(status: int) -> None:
    later = Resp(DATA.url, status, content=b"another answer", request=DATA.request)
    stray = Resp(ELSEWHERE, request=Req(ELSEWHERE, "xhr", False))
    script = Script(responses=[DATA, Resp(VIEW)], while_drawn=[later, stray])
    got = run(script, capture=["/bootstrapSession/"], picture=True)
    assert [c.content for c in got.captured] == [b"2;{}"]
    assert got.late_block == (403 if status == 403 else None)


def test_an_image_from_elsewhere_never_refuses_a_pictured_load() -> None:
    pixel = Resp(ELSEWHERE, request=Req(ELSEWHERE, "image", False))
    script = Script(responses=[pixel, DATA, Resp(VIEW)])
    assert run(script, capture=["/bootstrapSession/"], picture=True).captured
    with pytest.raises(FetchRefused):  # a plain load keeps the rule
        run(Script(responses=[pixel, DATA, Resp(VIEW)]), capture=["/bootstrapSession/"])


def test_a_refused_load_is_not_pictured() -> None:
    rec: dict[str, Any] = {}
    refused = Resp(DATA.url, 403, content=DATA.content, request=DATA.request)
    with pytest.raises(FetchRefused) as e:
        run(Script(responses=[refused, Resp(VIEW)]), rec, capture=["/bootstrapSession/"], picture=True)
    assert e.value.code == "blocked" and "screenshot" not in rec


def test_a_block_during_the_picture_counts_when_the_load_fails_anyway() -> None:
    later = Resp(DATA.url, 403, request=DATA.request)
    script = Script(responses=[DATA, Resp(VIEW, 503)], while_drawn=[later])
    with pytest.raises(FetchRefused) as e:
        run(script, capture=["/bootstrapSession/"], picture=True)
    assert e.value.code == "blocked" and e.value.status == 403


class _Devtools:
    """The DevTools session the redirect guard watches: it records what each paused request was answered with."""

    def __init__(self) -> None:
        self.said: list[tuple[str, str]] = []
        self.paused: Callable[[Any], None] = lambda event: None

    def new_cdp_session(self, page: Any) -> _Devtools:
        return self

    def add_init_script(self, script: str) -> None:
        self.script = script

    def on(self, event: str, handler: Callable[[Any], None]) -> None:
        self.paused = handler

    def send(self, method: str, params: dict[str, Any] | None = None) -> Any:
        if method == "Page.getFrameTree":
            return {"frameTree": {"frame": {"id": "top"}}}
        if params and "requestId" in params:
            self.said.append((params["requestId"], method.removeprefix("Fetch.")))
        return {}

    def step(
        self, name: str, url: str, kind: str = "Document", frame: str = "top", first: bool = False,
        restarts: str | None = None,
    ) -> None:  # fmt: skip
        """One paused request: marked a redirect unless ``first``; ``restarts`` names a request it goes on from."""
        hop = {} if first else {"redirectedRequestId": "before"}
        event = {"requestId": name, "request": {"url": url}, "resourceType": kind, "frameId": frame}
        self.paused(event | hop | {"networkId": restarts or name})


def _guard(devtools: _Devtools, *, keep_page: bool) -> bf._Redirects:
    guard = bf._Redirects(
        frozenset({"www.example.gov"}), lambda url: url.startswith("https://") and "cdn.example.com" not in url,
        lambda url: "/closed" not in url, [], keep_page, host="www.example.gov",
    )  # fmt: skip
    guard.watch(devtools, object())
    return guard


@pytest.mark.parametrize("keep_page", [True, False])
def test_every_request_is_judged_before_it_is_sent(keep_page: bool) -> None:
    devtools = _Devtools()
    guard = _guard(devtools, keep_page=keep_page)
    # A cross-origin restart of a fetch or module script carries no redirect mark: it is judged all the same.
    devtools.step("data", "https://www.example.gov/data", kind="Fetch", first=True)
    devtools.step("restart", "https://cdn.example.com/x", kind="Fetch", first=True, restarts="data")
    devtools.step(
        "restart-closed", "https://www.example.gov/closed", kind="Script", first=True, restarts="data"
    )
    devtools.step("image", "https://cdn.example.com/a.png", kind="Image")
    devtools.step("frame", "https://cdn.example.com/f", frame="child")
    devtools.step("page", "https://cdn.example.com/page")
    devtools.step("closed", "https://www.example.gov/closed")
    devtools.step("plain", "http://www.example.gov/health")
    devtools.step("fine", "https://www.example.gov/health")
    said = dict(devtools.said)
    sent = [n for n, v in said.items() if v == "continueRequest"]
    assert sent == ["data", "fine"]
    assert "https://cdn.example.com/page" in guard.strays  # the page's own always refuses
    closed = "https://www.example.gov/closed"  # the restart's, then the page's own
    assert guard.closed == ([closed] if keep_page else [closed, closed])
    assert bool(guard.unsent) is keep_page  # the finder drops the others
    others = ["https://cdn.example.com/x", "https://cdn.example.com/a.png"]
    assert guard.blocked == ([] if keep_page else others)  # without it they refuse the load too


def test_a_dropped_step_forgives_one_use_of_its_address_only() -> None:
    guard = _guard(_Devtools(), keep_page=True)
    stray = "https://cdn.example.com/same"
    guard.unsent[bf._plain(stray)] += 1
    guard.strays += [stray, stray]  # the dropped step's answer, and one another process really followed
    assert guard.sent_astray() == [stray]


def test_what_allow_raises_in_a_pause_is_raised_after_the_load() -> None:
    def broken(url: str) -> bool:
        raise FetchRefused("blocked", "refused", status=403)

    devtools = _Devtools()
    guard = bf._Redirects(frozenset(), lambda url: True, broken, [], True)
    guard.watch(devtools, object())
    devtools.step("one", "https://www.example.gov/a")
    assert devtools.said == [("one", "failRequest")]
    with pytest.raises(FetchRefused, match="refused"):
        guard.judged("www.example.gov")


def test_the_crawl_reads_every_hosts_robots_before_the_browser_opens(monkeypatch: pytest.MonkeyPatch) -> None:
    order: list[str] = []
    monkeypatch.setattr(
        bf,
        "browser_fetch",
        lambda url, **k: order.append(url) or SimpleNamespace(page=SimpleNamespace(content=b"")),
    )
    fetch = ds.browser_fetch_page(frozenset(), allow=lambda url: bool(order.append(url) or True))
    fetch("https://www.example.gov/a", frozenset({"www.example.gov", "example.gov"}))
    assert order == ["https://example.gov/", "https://www.example.gov/a"]


def test_every_caller_but_the_link_finder_refuses_a_stray_as_before(monkeypatch: pytest.MonkeyPatch) -> None:
    assert inspect.signature(bf.browser_fetch).parameters["keep_page_on_stray"].default is False
    asked: list[bool] = []
    page = SimpleNamespace(page=SimpleNamespace(content=b""))
    monkeypatch.setattr(bf, "browser_fetch", lambda url, **k: asked.append(k["keep_page_on_stray"]) or page)
    ds.browser_fetch_page(frozenset())("https://www.example.gov/a", frozenset())
    assert asked == [False]


def test_a_popups_request_and_another_sites_frame_are_never_let_out() -> None:
    page, guard = object(), bf._Redirects(frozenset(), lambda url: True, None, [], host="www.example.gov")

    def request(url: str, *, owner: Any = page, framed: bool = False) -> Any:
        frame = SimpleNamespace(page=owner, parent_frame=object() if framed else None)
        return SimpleNamespace(
            url=url, resource_type="document", frame=frame, is_navigation_request=lambda: True
        )

    def out(req: Any) -> bool:
        return guard.unwanted(req, frozenset(), page)

    assert out(request("https://www.example.gov/x", owner=object()))  # a popup's
    assert out(request("https://frames.other.gov/x", framed=True))
    assert out(request("https://data.example.gov/x", framed=True))  # another host: not surely one process
    assert not out(request("https://www.example.gov/x", framed=True))
    assert not out(request("https://frames.other.gov/x"))  # the allowlist judges the page itself


@pytest.mark.parametrize("keep_page", [True, False])
def test_a_step_stopped_before_it_is_sent_still_refuses_every_caller_but_the_finder(keep_page: bool) -> None:
    devtools = _Devtools()
    guard = _guard(devtools, keep_page=keep_page)
    stray = "https://cdn.example.com/data/2"
    devtools.step("data", stray, kind="Fetch")
    devtools.step("never", "https://cdn.example.com/never-asked-for", kind="Script", first=True)
    assert guard.sent_astray() == ([] if keep_page else [stray])  # a first request is just not made
    assert dict(devtools.said) == {"data": "failRequest", "never": "failRequest"}


# What a caller without the link finder's option gets for each kind of request, as the browser reports them:
# (name, address, kind, frame, first, restarts). No browser is needed, so CI runs it.
_OWN, _BAD, _SHUT = "https://www.example.gov/a", "https://cdn.example.com/x", "https://www.example.gov/closed"
_ASKED = ("1", _OWN, "Script", "top", True, None)
_DEFAULTS = {
    "a first request off the hosts": ([("1", _BAD, "Script", "top", True, None)], "loads"),
    "a script or no-cors fetch redirected": ([_ASKED, ("1", _BAD, "Script", "top", False, "1")], "redirect"),
    "a cross-origin restart": ([_ASKED, ("2", _BAD, "Fetch", "top", True, "1")], "redirect"),
    "the second of two data answers": (
        [_ASKED, ("2", _OWN, "Fetch", "top", True, None), ("2", _BAD, "Fetch", "top", False, "2")],
        "redirect",
    ),
    "a chain": ([_ASKED, ("1", _OWN, "Script", "top", False, "1"), ("1", _BAD, "Script", "top", False, "1")],
                "redirect"),
    "a frame redirected": ([("1", _OWN, "Document", "child", True, None),
                            ("1", _BAD, "Document", "child", False, "1")], "redirect"),
    "the page redirected": ([("1", _OWN, "Document", "top", True, None),
                             ("1", _BAD, "Document", "top", False, "1")], "redirect"),
    "a redirect to a closed path": ([_ASKED, ("1", _SHUT, "Script", "top", False, "1")], "robots"),
    "an allowed redirect": ([_ASKED, ("1", _OWN, "Script", "top", False, "1")], "loads"),
}  # fmt: skip


@pytest.mark.parametrize(("steps", "expected"), _DEFAULTS.values(), ids=list(_DEFAULTS))
def test_the_default_refuses_what_main_refused(steps: list[tuple[Any, ...]], expected: str) -> None:
    devtools = _Devtools()
    guard = _guard(devtools, keep_page=False)
    for name, url, kind, frame, first, restarts in steps:
        devtools.step(name, url, kind=kind, frame=frame, first=first, restarts=restarts)
    try:
        said = "redirect" if guard.judged("www.example.gov") else "loads"
    except FetchRefused as e:
        said = "robots" if e.code == "robots_disallowed" else e.code
    assert said == expected


def test_an_upgraded_step_is_known_however_the_address_is_written() -> None:
    devtools = _Devtools()
    guard = _guard(devtools, keep_page=True)
    devtools.step("one", "http://www.example.gov/")  # DevTools' spelling
    guard.strays.append("http://www.example.gov")  # the Location header's
    assert devtools.said == [("one", "fulfillRequest")] and guard.sent_astray() == []


def test_a_pictured_loads_stray_image_is_not_drawn_and_never_refuses() -> None:
    devtools = _Devtools()
    guard = bf._Redirects(frozenset(), lambda url: "cdn.example.com" not in url, None, [], picture=True)
    guard.watch(devtools, object())
    devtools.step("image", "https://cdn.example.com/a.png", kind="Image")
    assert dict(devtools.said) == {"image": "failRequest"} and guard.sent_astray() == []
    devtools.step("script", "https://cdn.example.com/a.js", kind="Script")
    assert guard.sent_astray() == ["https://cdn.example.com/a.js"]


def test_the_pages_own_redirect_into_an_address_never_opened_is_not_sent() -> None:
    devtools = _Devtools()
    guard = bf._Redirects(frozenset(), lambda url: True, None, [], True, opens=lf.openable)
    guard.watch(devtools, object())
    devtools.step("script", "https://www.example.gov/_api/x", kind="Script")  # a page's own machinery
    devtools.step("page", "https://www.example.gov/wp-json/wp/v2")
    assert dict(devtools.said) == {"script": "continueRequest", "page": "failRequest"}
    with pytest.raises(FetchRefused, match="never opens"):
        guard.judged("www.example.gov")


def _vendor() -> lf.VendorFolders:
    county = frozenset({"www.example.gov", "example.gov"})
    town = frozenset({"town.example.gov"})
    return lf.VendorFolders(
        [
            (county, lf.Folder.parse("cms.example.com/sites/county/")),
            (town, lf.Folder.parse("files.example.com/town/")),
        ]
    )


def test_a_robots_txt_redirect_is_followed_into_the_sites_vendor_folder_only() -> None:
    hosts = frozenset({"www.example.gov", "town.example.gov"}) | _vendor().hosts
    reach, gate, within = _vendor().narrow("https://www.example.gov/robots.txt", hosts, None)
    assert reach == {"www.example.gov", "town.example.gov", "cms.example.com"}  # not the other site's vendor
    assert gate is not None and within is not None
    devtools = _Devtools()
    guard = bf._Redirects(
        reach, lambda url: bf.request_allowed(url, reach), gate, [], host="www.example.gov", within=within
    )
    guard.watch(devtools, object())
    devtools.step("asked", "https://www.example.gov/robots.txt", first=True)
    devtools.step("own", "https://cms.example.com/sites/county/robots.txt")
    devtools.step("root", "https://cms.example.com/robots.txt")
    devtools.step("other", "https://cms.example.com/sites/other/robots.txt")
    devtools.step("up", "https://cms.example.com/sites/county/..%2fother/robots.txt")
    sent = [name for name, said in devtools.said if said == "continueRequest"]
    assert sent == ["asked", "own", "root"]  # the vendor's own robots.txt is read to be obeyed
    # Refused like any redirect off the hosts, which the crawl records as a start page on another host.
    assert guard.judged("www.example.gov") == [
        "https://cms.example.com/sites/other/robots.txt",
        "https://cms.example.com/sites/county/..%2fother/robots.txt",
    ]


def test_robots_still_decides_inside_a_vendor_folder_and_each_load_gets_its_sites_folder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    got: list[tuple[str, dict[str, Any]]] = []
    page = SimpleNamespace(page=SimpleNamespace(content=b"", final_url=""))
    monkeypatch.setattr(bf, "browser_fetch", lambda url, **k: got.append((url, k)) or page)
    read: list[str] = []

    def allow(url: str) -> bool:
        read.append(url)
        return "closed" not in url

    fetch = ds.browser_fetch_page(frozenset(), allow=allow, folders=_vendor())
    fetch("https://www.example.gov/a", frozenset({"www.example.gov"}))
    assert read == ["https://cms.example.com/"]  # read before the browser opens
    kw = got[-1][1]
    assert kw["allowed_hosts"] == {"www.example.gov", "cms.example.com"}
    inside = "https://cms.example.com/sites/county/report.pdf"
    assert kw["allow"](inside) and kw["within"](inside)
    assert not kw["allow"]("https://cms.example.com/sites/county/closed.pdf")
    assert not kw["allow"]("https://cms.example.com/sites/other/x.pdf")
    assert not kw["allow"]("https://files.example.com/town/x.pdf")
    # A vendor address is opened as its own site's, and a site with no folder reaches no vendor.
    fetch(inside, frozenset({"cms.example.com"}))
    assert got[-1][1]["allowed_hosts"] == {"cms.example.com"}
    other = frozenset({"health.example.gov", "cms.example.com"})
    fetch("https://health.example.gov/a", other)
    assert got[-1][1]["allowed_hosts"] == {"health.example.gov"}
    assert not got[-1][1]["allow"](inside)


@pytest.mark.parametrize("status", [401, 403, 429])
def test_a_block_after_a_redirect_names_the_host_that_answered(status: int) -> None:
    vendor = "https://cms.example.com/sites/county/robots.txt"
    hosts = frozenset({"dash.example.gov", "cms.example.com"})
    script = Script(responses=[Resp(vendor, status, request=Req(vendor))])
    with pytest.raises(FetchRefused) as e:
        bf.browser_fetch(
            VIEW, allowed_hosts=hosts, playwright=fake_playwright(script, {}), resolve=resolver()
        )
    assert (e.value.code, e.value.host) == ("blocked", "cms.example.com")


def test_a_refused_robots_txt_is_told_under_the_host_that_answered() -> None:
    told: list[tuple[str, int | None]] = []

    def refused(url: str, hosts: frozenset[str]) -> bytes:
        raise FetchRefused("blocked", "refused", status=403, host="cms.example.com")

    robots = ds.robots_for(
        frozenset({"www.example.gov"}), frozenset(), refused, Pace(10, sleep=lambda s: None)
    )
    token = REFUSALS.set(lambda host, status: told.append((host, status)))
    try:
        with pytest.raises(FetchRefused):
            robots.wait_turn("https://www.example.gov/a")
    finally:
        REFUSALS.reset(token)
    assert told == [("cms.example.com", 403)]
