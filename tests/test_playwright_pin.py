"""The Playwright pin and the Chromium build its comment names (#361).

pyproject.toml's comment on the Playwright pin names the Chromium revision the browser jobs get from Playwright's own
image (tests/test_playwright_image.py keeps that image's tag equal to the pin). The browser fetcher
(tests/test_browser_fetch.py) runs against a fake, so a bump whose driver wants another revision than the comment
names would go unnoticed until run time. This test reads the installed driver's own browsers.json and fails the bump
in CI instead, so the comment never names a revision the pin does not use.
"""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

import playwright

ROOT = Path(__file__).resolve().parents[1]
PIN_COMMENT = re.compile(r"#\s*Pinned to the Chromium build \(revision (?P<rev>\d+)\)")


def _pinned_revision() -> str:
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    found = PIN_COMMENT.findall(text)
    assert len(found) == 1, (
        "pyproject.toml must name the Chromium revision once, in the Playwright pin's comment"
    )
    return str(found[0])


def _pinned_version() -> str:
    dev = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["dependency-groups"]["dev"]
    (pin,) = [d for d in dev if isinstance(d, str) and d.startswith("playwright")]
    assert pin.startswith("playwright=="), f"the dev pin must be exact: {pin}"
    return pin.removeprefix("playwright==")


def test_the_installed_playwright_is_the_pinned_one() -> None:
    from importlib.metadata import version

    assert version("playwright") == _pinned_version(), playwright.__file__


def test_the_drivers_chromium_revision_is_the_one_the_pin_names() -> None:
    browsers = Path(playwright.__file__).parent / "driver" / "package" / "browsers.json"
    revisions = {
        b["name"]: str(b["revision"])
        for b in json.loads(browsers.read_text(encoding="utf-8"))["browsers"]
        if b["name"] in ("chromium", "chromium-headless-shell")
    }
    want = _pinned_revision()
    assert revisions and set(revisions.values()) == {want}, (
        f"Playwright {_pinned_version()}'s driver wants Chromium {revisions}, but pyproject.toml's comment names"
        f" revision {want}: update the comment with the pin, and the browser jobs' image with both"
        " (tests/test_playwright_image.py)."
    )
