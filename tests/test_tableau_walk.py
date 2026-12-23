"""Walking a Tableau place filter: tabdoc answers, missing places, and a fake filter menu."""

from __future__ import annotations

import json
from typing import Any

import pytest

from health_data_registry.adapters import tableau as tb
from health_data_registry.adapters.tableau_walk import WalkResult, list_choices, view_for_url, walk_filter
from health_data_registry.fetch import FetchRefused
from health_data_registry.registry import TableauView
from tests.tableau_helpers import entry, raw

PLACE = {
    "vizDataColumns": [
        {
            "paneIndices": [0],
            "columnIndices": [0],
            "fn": "[x]",
            "fieldCaption": "Location",
            "dataType": "cstring",
        },
        {
            "paneIndices": [0],
            "columnIndices": [1],
            "fn": "[x]",
            "fieldCaption": "SUM(Cases)",
            "dataType": "integer",
        },
    ],
    "paneColumnsList": [
        {
            "vizPaneColumns": [
                {"valueIndices": [], "aliasIndices": [0]},
                {"valueIndices": [0], "aliasIndices": []},
            ]
        }
    ],
}


def boot_place(place: str, cases: int) -> bytes:
    dictionary = {
        "0": {
            "dataColumns": [
                {"dataType": "cstring", "dataValues": [place]},
                {"dataType": "integer", "dataValues": [cases]},
            ]
        }
    }
    holder = {"genVizDataPresModel": {"paneColumnsData": PLACE}}
    payload = {
        "secondaryInfo": {
            "presModelMap": {
                "dataDictionary": {
                    "presModelHolder": {"genDataDictionaryPresModel": {"dataSegments": dictionary}}
                },
                "vizData": {
                    "presModelHolder": {
                        "genPresModelMapPresModel": {"presModelMap": {"Cases": {"presModelHolder": holder}}}
                    }
                },
            }
        }
    }
    text = json.dumps(payload, separators=(",", ":"))
    head = json.dumps({"sheetName": "CountyCases"}, separators=(",", ":"))
    return f"{len(head)};{head}{len(text)};{text}".encode()


def tabdoc_place(place: str, cases: int) -> bytes:
    body = {
        "vqlCmdResponse": {
            "layoutStatus": {
                "applicationPresModel": {
                    "dataDictionary": {
                        "dataSegments": {
                            "0": {
                                "dataColumns": [
                                    {"dataType": "cstring", "dataValues": [place]},
                                    {"dataType": "integer", "dataValues": [cases]},
                                ]
                            }
                        }
                    },
                    "workbookPresModel": {
                        "dashboardPresModel": {
                            "zones": {
                                "1": {
                                    "worksheet": "Cases",
                                    "presModelHolder": {"visual": {"vizData": {"paneColumnsData": PLACE}}},
                                }
                            }
                        }
                    },
                }
            }
        }
    }
    return json.dumps(body).encode()


HASH = tb.read_worksheets(boot_place("Alcona", 3))["Cases"].layout_hash


def walked_entry(*, period: str | None = None) -> Any:
    return entry({"Cases": HASH}, walk_filter="County", walk_place_field="Location", period=period)


def serve_walk(
    choices: tuple[str, ...],
    bodies: tuple[bytes, ...],
    shown: tuple[str, ...],
    first: bytes | None = None,
) -> Any:
    body = first if first is not None else boot_place(choices[0], 3)

    def get(url: str) -> Any:
        return raw(url, body, walk_choices=choices, walk_bodies=bodies, walk_shown=shown)

    return get


def test_tabdoc_reads_the_same_layout_as_bootstrap() -> None:
    boot = tb.read_worksheets(boot_place("Alcona", 3))["Cases"]
    walked = tb.read_tabdoc(tabdoc_place("Alcona", 3))["Cases"]
    assert walked.layout_hash == boot.layout_hash
    assert walked.records[0]["Location (alias)"] == "Alcona"
    assert walked.records[0]["SUM(Cases)"] == 3


def test_a_walked_view_keeps_every_chosen_place() -> None:
    e = walked_entry(period="All Time")
    get = serve_walk(
        ("Alcona", "Alger"),
        (b"", tabdoc_place("Alger", 4)),
        ("Alcona", "Alger"),
    )
    (page,) = tb.pages(e, get)
    places = [(r["filter_value"], r["Location (alias)"], r["SUM(Cases)"]) for r in page.records]
    assert places == [("Alcona", "Alcona", 3), ("Alger", "Alger", 4)]
    assert {r["period"] for r in page.records} == {"All Time"}
    assert "period" in tb.publisher_fields(e, get)


def test_a_listed_place_missing_from_the_answers_stops_the_read() -> None:
    e = walked_entry()
    get = serve_walk(("Alcona", "Alger"), (b"", b""), ("Alcona", "Alger"))
    with pytest.raises(tb.TableauLayoutError, match="Alger"):
        list(tb.pages(e, get))


def test_a_page_that_shows_another_place_stops_the_read() -> None:
    e = walked_entry()
    get = serve_walk(("Alcona", "Alger"), (b"", tabdoc_place("Alger", 4)), ("Alcona", "Alcona"))
    with pytest.raises(tb.TableauLayoutError, match="showed"):
        list(tb.pages(e, get))


def test_a_walk_view_without_walk_answers_is_refused() -> None:
    e = walked_entry()

    def get(url: str) -> Any:
        return raw(url, boot_place("Alcona", 3))

    with pytest.raises(tb.TableauLayoutError, match="were not walked"):
        list(tb.pages(e, get))


def test_view_for_url_finds_only_a_walked_view() -> None:
    walked = TableauView(
        view="TrendCoverageCounty",
        worksheets={"Cases": HASH},
        walk_filter="County",
        walk_place_field="Location",
    )
    plain = TableauView(view="TrendStateCovg", worksheets={"Cases": HASH})
    url = "https://dash.example.gov/views/Toy/TrendCoverageCounty?:embed=y"
    assert view_for_url([plain, walked], url) is walked
    assert view_for_url([plain, walked], "https://dash.example.gov/views/Toy/TrendStateCovg") is None


class Node:
    def __init__(self, page: FakePage, kind: str, title: str = "") -> None:
        self.page, self.kind, self.title = page, kind, title

    def count(self) -> int:
        if self.kind == "title":
            return 1 if self.page.has_filter else 0
        if self.kind == "combo":
            return 1
        if self.kind == "items":
            return len(self.page.visible())
        if self.kind == "item":
            return 1 if self.title in self.page.visible() else 0
        if self.kind == "scroll":
            return 1
        return 0

    @property
    def first(self) -> Node:
        return self

    def nth(self, i: int) -> Node:
        return Node(self.page, "link", self.page.visible()[i])

    def locator(self, sel: str) -> Node:
        if "CategoricalFilter" in sel or sel == '[role="combobox"]':
            return Node(self.page, "combo" if "combobox" in sel else "root")
        return Node(self.page, "root")

    def click(self) -> None:
        if self.kind == "combo":
            self.page.menu_open = True
            return
        if self.kind in {"item", "link"} and self.title:
            self.page.choose(self.title)

    def inner_text(self) -> str:
        if self.kind == "combo":
            return self.page.selected
        return self.title

    def get_attribute(self, name: str) -> str | None:
        return self.title if name == "title" else None

    def evaluate(self, _script: str) -> bool:
        return self.page.scroll()


class FakePage:
    def __init__(self, places: list[str], *, window: int = 2, has_filter: bool = True) -> None:
        self.places = places
        self.window = window
        self.has_filter = has_filter
        self.offset = 0
        self.menu_open = False
        self.selected = places[0]
        self.handler: Any = lambda r: None
        self.pending: list[Any] = []

    def visible(self) -> list[str]:
        if not self.menu_open:
            return []
        return self.places[self.offset : self.offset + self.window]

    def scroll(self) -> bool:
        if self.offset + self.window >= len(self.places):
            return False
        self.offset += 1
        return True

    def choose(self, title: str) -> None:
        self.selected = title
        self.menu_open = False
        body = tabdoc_place(title, 4)
        url = "https://dash.example.gov/vizql/sessions/x/commands/tabdoc/notify-first-client-render-occurred"
        if getattr(self, "drop_first_body", False) and title != self.places[0]:
            self.drop_first_body = False

            def gone(_self: Any = None) -> bytes:
                from playwright.sync_api import Error

                raise Error("response body is gone")

            self.pending.append(type("R", (), {"url": url, "body": gone})())
        self.pending.append(
            type(
                "R",
                (),
                {
                    "url": url,
                    "body": lambda self, b=body: b,
                },
            )()
        )

    def locator(self, sel: str) -> Node:
        if sel.startswith("h3.FilterTitle"):
            return Node(self, "title")
        if sel == ".CFOuterContainer .FIItem a":
            return Node(self, "items")
        if sel.startswith('.CFOuterContainer .FIItem a[title="'):
            title = sel.split('title="', 1)[1][:-2]
            return Node(self, "item", title)
        if sel == ".CFOuterContainer .CFInnerContainer":
            return Node(self, "scroll")
        return Node(self, "root")

    def on(self, event: str, handler: Any) -> None:
        assert event == "response"
        self.handler = handler

    def wait_for_timeout(self, _ms: float) -> None:
        while self.pending:
            self.handler(self.pending.pop(0))


def test_the_filter_menu_is_scrolled_until_every_place_is_listed() -> None:
    page = FakePage(["Alcona", "Alger", "Allegan"], window=2)
    assert list_choices(page, "County") == ["Alcona", "Alger", "Allegan"]


def test_walk_chooses_each_place_and_waits_between_choices() -> None:
    page = FakePage(["Alcona", "Alger"], window=2)
    slept: list[float] = []
    view = TableauView(
        view="TB", worksheets={"Cases": HASH}, walk_filter="County", walk_place_field="Location"
    )
    got = walk_filter(page, view, sleep=slept.append, pace_s=10.0)
    assert isinstance(got, WalkResult)
    assert got.choices == ("Alcona", "Alger")
    assert got.shown == ("Alcona", "Alger")
    assert got.bodies[0] == b""  # already showing the default place
    assert tb.read_tabdoc(got.bodies[1])["Cases"].records[0]["Location (alias)"] == "Alger"
    assert slept == [10.0]


def test_a_tabdoc_body_playwright_can_no_longer_read_is_skipped() -> None:
    page = FakePage(["Alcona", "Alger"], window=2)
    page.drop_first_body = True
    view = TableauView(
        view="TB", worksheets={"Cases": HASH}, walk_filter="County", walk_place_field="Location"
    )
    got = walk_filter(page, view, sleep=lambda _s: None, pace_s=10.0)
    assert got.bodies[0] == b""
    assert tb.read_tabdoc(got.bodies[1])["Cases"].records[0]["Location (alias)"] == "Alger"


def test_a_missing_filter_stops_the_walk() -> None:
    page = FakePage(["Alcona"], has_filter=False)
    with pytest.raises(FetchRefused, match="County"):
        list_choices(page, "County")


def test_the_walk_waits_for_a_filter_drawn_after_the_data() -> None:
    class DrawnLate(FakePage):
        waits = 0

        def wait_for_timeout(self, _ms: float) -> None:
            self.waits += 1
            self.has_filter = self.waits >= 3
            super().wait_for_timeout(_ms)

    page = DrawnLate(["Alcona", "Alger"], window=2, has_filter=False)
    view = TableauView(
        view="TB", worksheets={"Cases": HASH}, walk_filter="County", walk_place_field="Location"
    )
    assert walk_filter(page, view, sleep=lambda _s: None).choices == ("Alcona", "Alger")
