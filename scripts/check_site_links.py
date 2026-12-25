"""The broken-link check of the pages in site/ (.github/workflows/pages.yml; standard library only).

    python3 -I scripts/check_site_links.py            # links within the site
    python3 -I scripts/check_site_links.py --outside  # and ask each outside address whether it is there

A link within the site must name a file in site/ and, with #, an id in it. An outside address fails only when its
server says the page is gone (404 or 410): some sites refuse or time out an automated request, which is printed
and passes.
"""

from __future__ import annotations

import http.client
import sys
import urllib.error
import urllib.request
from html.parser import HTMLParser
from pathlib import Path

SITE = Path(__file__).resolve().parents[1] / "site"
GONE = (404, 410)


class Page(HTMLParser):
    """The links and ids of one page."""

    def __init__(self) -> None:
        super().__init__()
        self.links: list[str] = []
        self.ids: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        found = dict(attrs)
        if found.get("id"):
            self.ids.append(str(found["id"]))
        for name in ("href", "src"):
            if found.get(name):
                self.links.append(str(found[name]))


def read(site: Path) -> dict[str, Page]:
    out = {}
    for path in sorted(site.glob("*.html")):
        page = Page()
        page.feed(path.read_text(encoding="utf-8"))
        out[path.name] = page
    return out


def broken_inside(site: Path) -> list[str]:
    """Links within the site that name no file or no id."""
    pages = read(site)
    out = []
    for name, page in pages.items():
        out += [f"{name}: id {i!r} is used twice" for i in {i for i in page.ids if page.ids.count(i) > 1}]
        for link in page.links:
            if "://" in link:
                continue
            target, _, anchor = link.partition("#")
            target = target or name
            # Pages serves only the folder's own files: a path out of it works here and 404s there.
            missing = "/" in target or not (site / target).is_file()
            if missing or (anchor and anchor not in pages.get(target, Page()).ids):
                out.append(f"{name}: broken link {link!r}")
    return out


def outside(site: Path) -> list[str]:
    """Every https address the pages link to."""
    return sorted(
        {link for page in read(site).values() for link in page.links if link.startswith("https://")}
    )


def gone(url: str, site_address: str) -> bool:
    """Whether the server says the page is gone. The site's own address is skipped: it is not up before a deploy."""
    if url.startswith(site_address):
        return False
    opener = urllib.request.build_opener()
    opener.addheaders = [("User-Agent", "link-check")]
    try:
        with opener.open(url.partition("#")[0], timeout=30):
            return False
    except urllib.error.HTTPError as err:
        print(f"  {err.code} {url}")
        return err.code in GONE
    except (
        OSError,
        http.client.HTTPException,
    ) as err:  # URLError, a timeout or a connection dropped part way
        print(f"  no answer ({err}) {url}")
        return False


def _report(bad: list[str]) -> int:
    for line in bad:
        print(line)
    print(f"{len(bad)} broken link(s)" if bad else "no broken links")
    return 1 if bad else 0


def main(argv: list[str]) -> int:
    bad = broken_inside(SITE)
    if "--outside" in argv:
        # The hosted tool's address answers only Claude's requests, and the preview image is the site's own.
        start = (SITE / "index.html").read_text(encoding="utf-8")
        own = start.partition('property="og:url" content="')[2].partition('"')[0]
        if not own:  # every address starts with "", so nothing would be checked
            return _report([*bad, "index.html names no og:url, so the outside links can't be checked"])
        bad += [f"gone: {url}" for url in outside(SITE) if gone(url, own)]
    return _report(bad)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
