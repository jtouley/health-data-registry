#!/usr/bin/env python3
"""A live check of browser_fetch's request guard in a real Chromium, run by hand (no CI job launches a browser).

Local HTTPS servers under made-up names; nothing outside is asked. Each case pins what a caller without
``keep_page_on_stray`` gets, and that the refused host is asked nothing. Certificate checks stay on: the one
certificate made for the run is trusted in a throwaway home folder. Needs ``openssl``, ``certutil``
(libnss3-tools) and port 443. It only ever reaches localhost.
``HDR_CHROMIUM`` names another Chromium than Playwright's own.
"""

from __future__ import annotations

import functools
import os
import ssl
import subprocess
import sys
import tempfile
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from playwright.sync_api import sync_playwright

from health_data_registry.browser_fetch import browser_fetch
from health_data_registry.fetch import FetchRefused

BAD = "https://bad.test/stray"
# name: (the page's body, or None for a page that redirects itself; what the fetch says)
CASES: dict[str, tuple[str | None, str]] = {
    "plain": ("", "ok"),
    "first request off the hosts": (f'<script src="{BAD}"></script><img src="{BAD}">', "ok"),
    "script redirected": ('<script src="/hop"></script>', "redirect_refused"),
    "module redirected": ('<script type="module" src="/hop"></script>', "redirect_refused"),
    "crossorigin script redirected": ('<script crossorigin src="/hop"></script>', "redirect_refused"),
    "fetch redirected": ('<script>fetch("/hop").catch(()=>0)</script>', "redirect_refused"),
    "no-cors fetch redirected": ('<script>fetch("/hop",{mode:"no-cors"})</script>', "redirect_refused"),
    "worker's fetch redirected": ('<script>new Worker("/w.js")</script>', "redirect_refused"),
    "second data answer redirected": (
        '<script>fetch("/data/1").then(()=>fetch("/data/2")).catch(()=>0)</script>',
        "redirect_refused",
    ),
    "frame redirected": ('<iframe src="/hop"></iframe>', "redirect_refused"),
    "page redirected": (None, "redirect_refused"),
    "frame of another allowed host": ('<iframe src="https://c.other.test/x"></iframe>', "redirect_refused"),
    "popup by a scripted click": (
        f'<a id="a" target="_blank" href="{BAD}">x</a><script>a.click()</script>',
        "ok",
    ),
    "redirect to a closed path": ('<script src="/to-closed"></script>', "robots_disallowed"),
}
asked: list[tuple[str, str]] = []
current = [""]


class Site(BaseHTTPRequestHandler):
    def log_message(self, *args: Any) -> None:
        return None

    def do_GET(self) -> None:
        asked.append((self.headers["host"].split(":")[0], self.path))
        body = CASES[current[0]][0]
        to = {"/hop": BAD, "/data/2": BAD, "/to-closed": "/closed"}.get(self.path)
        if self.path == "/start" and body is None:
            to = BAD
        self.send_response(302 if to else 200)
        if to:
            self.send_header("location", to)
        kind = "text/javascript" if self.path == "/w.js" else "text/html"
        self.send_header("content-type", kind)
        self.send_header("access-control-allow-origin", "*")
        self.end_headers()
        if self.path == "/start":
            self.wfile.write(f"<html><body>x{body or ''}</body></html>".encode())
        else:
            self.wfile.write(b'fetch("/hop")' if self.path == "/w.js" else b"x")


@contextmanager
def chromium(home: str) -> Iterator[Any]:
    """Playwright, with its launch told to find the made-up names here, in ``home``, whose store trusts them."""
    with sync_playwright() as pw:

        class Launcher:
            def launch(self, **options: Any) -> Any:
                options["args"] = [
                    "--no-proxy-server",
                    "--host-resolver-rules=MAP *.test 127.0.0.1,MAP * ~NOTFOUND",
                ]
                options["env"] = {**options.get("env", {}), "HOME": home}
                return pw.chromium.launch(executable_path=os.environ.get("HDR_CHROMIUM") or None, **options)

        yield type("Playwright", (), {"chromium": Launcher()})()


def outcome(name: str, home: str) -> str:
    current[0] = name
    asked.clear()
    try:
        browser_fetch(
            "https://a.test/start",
            allowed_hosts=frozenset({"a.test", "c.other.test"}),
            capture=("/data/",) if "data" in name else (),
            allow=lambda url: not url.endswith("/closed"),
            resolve=lambda host: ["127.0.0.1"],
            playwright=functools.partial(chromium, home),
            timeout=15,
            capture_wait=2,
        )
    except FetchRefused as e:
        return e.code
    return "ok"


def main() -> int:
    for name in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy", "HDR_HTTPS_PROXY"):
        os.environ.pop(name, None)
    with tempfile.TemporaryDirectory() as folder:
        cert, key = Path(folder) / "c.pem", Path(folder) / "k.pem"
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=a.test",
             "-addext", "subjectAltName=DNS:a.test,DNS:bad.test,DNS:c.other.test",
             "-keyout", str(key), "-out", str(cert)],
            check=True, capture_output=True,
        )  # fmt: skip
        store = Path(folder) / ".pki" / "nssdb"
        store.mkdir(parents=True)
        nss = ["certutil", "-d", f"sql:{store}"]
        subprocess.run([*nss, "-N", "--empty-password"], check=True, capture_output=True)
        subprocess.run(
            [*nss, "-A", "-t", "C,,", "-n", "check", "-i", str(cert)], check=True, capture_output=True
        )
        server = ThreadingHTTPServer(("127.0.0.1", 443), Site)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(cert, key)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        wrong = 0
        for name, (_, expected) in CASES.items():
            said = outcome(name, folder)
            sent = [path for host, path in asked if host == "bad.test" or path == "/closed"]
            good = said == expected and not sent
            wrong += not good
            print(f"{'ok  ' if good else 'FAIL'} {name}: {said}, expected {expected}; refused asked {sent}")
        server.shutdown()
    return 1 if wrong else 0


if __name__ == "__main__":
    sys.exit(main())
