"""Walk a Tableau view's named place filter, keeping the browser session open after the first load.

County, health-department and region pages show only the default place. This reader opens the filter the catalog
names, reads every value from the menu, chooses each one, and keeps Tableau's ``/commands/tabdoc/`` answers. It uses
the same host, workbook and block rules as the first load: hidden toolbars are not enabled, and .twb/.twbx files
are never downloaded. Ten seconds pass between choices. A listed place that never appears in the answers, or a
page that shows a different place from the one chosen, stops the read.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from health_data_registry.fetch import FetchRefused
from health_data_registry.registry import TableauView

TABDOC = "/commands/tabdoc/"
CHOICE_WAIT_S = 30.0
SCROLL_STEPS = 80


@dataclass(frozen=True)
class WalkResult:
    """Each filter value, the tabdoc body after choosing it (empty if Tableau sent none), and the place shown."""

    choices: tuple[str, ...]
    bodies: tuple[bytes, ...]
    shown: tuple[str, ...]


def view_for_url(views: Sequence[TableauView], url: str) -> TableauView | None:
    """The walked view this URL opens, if the catalog names a filter on it."""
    path = urlsplit(url).path.rstrip("/")
    for view in views:
        if view.walk_filter and (path.endswith("/" + view.view) or path.endswith("/" + view.view + "/")):
            return view
    return None


def _title(page: Any, name: str) -> Any:
    loc = page.locator(f'h3.FilterTitle[title="{name}"]')
    if loc.count() != 1:
        raise FetchRefused(
            "no_data",
            f"The dashboard no longer shows the filter {name!r}, so its places could not be read.",
        )
    return loc


def _wait_for_filter(page: Any, name: str) -> None:
    """Give the dashboard time to draw the filter: its data can arrive before its controls do."""
    for _ in range(SCROLL_STEPS):
        if page.locator(f'h3.FilterTitle[title="{name}"]').count():
            return
        page.wait_for_timeout(250)


def _root(page: Any, name: str) -> Any:
    return _title(page, name).locator("xpath=ancestor::div[contains(@class,'CategoricalFilter')]")


def _combo_text(root: Any) -> str:
    combo = root.locator('[role="combobox"]')
    if combo.count() < 1:
        return ""
    return str(combo.first.inner_text() or "").strip()


def _open_menu(page: Any, root: Any) -> None:
    combo = root.locator('[role="combobox"]')
    if combo.count() < 1:
        raise FetchRefused(
            "no_data", "The dashboard filter has no list to open, so its places could not be read."
        )
    combo.first.click()
    page.wait_for_timeout(500)


def _visible_choices(page: Any) -> list[str]:
    found: list[str] = []
    items = page.locator(".CFOuterContainer .FIItem a")
    for i in range(items.count()):
        node = items.nth(i)
        title = (node.get_attribute("title") or node.inner_text() or "").strip()
        if title and title not in found:
            found.append(title)
    return found


def _scroll_menu(page: Any) -> bool:
    box = page.locator(".CFOuterContainer .CFInnerContainer")
    if box.count() < 1:
        return False
    moved = box.first.evaluate(
        """el => {
          const before = el.scrollTop;
          el.scrollTop = before + Math.max(el.clientHeight - 8, 40);
          return el.scrollTop > before;
        }"""
    )
    page.wait_for_timeout(200)
    return bool(moved)


def list_choices(page: Any, name: str) -> list[str]:
    """Every value of the named filter, scrolling the menu because Tableau draws only the visible rows."""
    root = _root(page, name)
    _open_menu(page, root)
    seen: list[str] = []
    for _ in range(SCROLL_STEPS):
        for title in _visible_choices(page):
            if title not in seen:
                seen.append(title)
        if not _scroll_menu(page):
            break
    if not seen:
        raise FetchRefused(
            "no_data",
            f"The dashboard filter {name!r} listed no places, so none could be read.",
        )
    return seen


def _choose(page: Any, name: str, choice: str) -> None:
    root = _root(page, name)
    if _combo_text(root) == choice:
        return
    _open_menu(page, root)
    for _ in range(SCROLL_STEPS):
        target = page.locator(f'.CFOuterContainer .FIItem a[title="{choice}"]')
        if target.count():
            target.first.click()
            page.wait_for_timeout(500)
            return
        if not _scroll_menu(page):
            break
    raise FetchRefused(
        "no_data",
        f"The dashboard filter {name!r} no longer lists {choice!r}, so that place was not read.",
    )


def _tabdoc_bodies(captured: list[bytes]) -> bytes:
    for body in reversed(captured):
        if b"vqlCmdResponse" in body[:4000] or body[:1] == b"{":
            return body
    return b""


def walk_filter(
    page: Any,
    view: TableauView,
    *,
    sleep: Callable[[float], None] = time.sleep,
    pace_s: float = 10.0,
) -> WalkResult:
    """Choose every value of ``view.walk_filter`` and return the tabdoc answer and page text after each."""
    name = view.walk_filter or ""
    captured: list[bytes] = []

    # Playwright is the optional browser extra. The walk only runs in a browser session, so the import is here.
    from playwright.sync_api import Error as PlaywrightError

    def on_response(resp: Any) -> None:
        path = urlsplit(str(resp.url)).path
        if TABDOC not in path:
            return
        try:
            body = resp.body()
        except PlaywrightError:
            # Playwright drops a response body once the page has moved on. That answer is missed, not invented.
            return
        if body:
            captured.append(body)

    page.on("response", on_response)
    _wait_for_filter(page, name)
    choices = list_choices(page, name)
    bodies: list[bytes] = []
    shown: list[str] = []
    for i, choice in enumerate(choices):
        if i:
            sleep(pace_s)
        captured.clear()
        _choose(page, name, choice)
        deadline = time.monotonic() + CHOICE_WAIT_S
        while time.monotonic() < deadline and not _tabdoc_bodies(captured):
            page.wait_for_timeout(250)
        bodies.append(_tabdoc_bodies(captured))
        shown.append(_combo_text(_root(page, name)))
    return WalkResult(tuple(choices), tuple(bodies), tuple(shown))
