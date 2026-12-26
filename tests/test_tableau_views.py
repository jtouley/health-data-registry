"""A Tableau view's own settings: the period its title states, the value a filter left at its default has selected,
and views read once (all on made-up answers)."""

from __future__ import annotations

from typing import Any

import pytest

from health_data_registry import history
from health_data_registry.adapters import tableau as tb
from health_data_registry.registry import CatalogEntry, History, TableauView
from health_data_registry.store import RawFetch
from tests.tableau_helpers import boot, col, entry, pane, raw

DATA = {"integer": [7, 9], "cstring": ["Kent", "Wayne"]}
SHEET = {
    "vizDataColumns": [col("County", "cstring", [0], [0]), col("SUM(Cases)", "integer", [0], [1])],
    "paneColumnsList": [pane(([], [-1, -2]), ([0, 1], []))],
}


def answer(**kw: Any) -> bytes:
    return boot({"Map": SHEET}, DATA, **kw)


def season(value: str, on: tuple[str, ...] = ("Map",)) -> tuple[tuple[str, str, tuple[str, ...]], ...]:
    return (("Season", value, on),)


def with_view(**kw: Any) -> CatalogEntry:
    sheets = tb.read_worksheets(answer())
    base = entry({"Map": sheets["Map"].layout_hash}, views=("Main",))
    spec = base.source.tableau
    assert spec is not None
    views = [TableauView.model_validate({**spec.views[0].model_dump(), **kw})]
    if more := kw.get("_more"):
        views = more
    source = base.source.model_copy(update={"tableau": spec.model_copy(update={"views": views})})
    return base.model_copy(update={"source": source})


def records(e: CatalogEntry, body: bytes, **kw: Any) -> list[dict[str, Any]]:
    return [r for page in tb.pages(e, lambda url: raw(url, body), **kw) for r in page.records]


def test_the_period_the_title_states_is_written_on_every_row() -> None:
    body = answer(titles=("Gonorrhea Trends 2019-2024", "1,000 cases 2019-2024"))
    got = records(with_view(period_text=r".* Trends (\d{4}-\d{4})"), body)
    assert {r["period"] for r in got} == {"2019-2024"}


@pytest.mark.parametrize("titles", [(), ("Trends",), ("A Trends 2019-2024", "B Trends 2019-2025")])
def test_a_title_that_states_no_one_period_reads_nothing(titles: tuple[str, ...]) -> None:
    with pytest.raises(tb.TableauLayoutError, match="period_text"):
        records(with_view(period_text=r".* Trends (\d{4}-\d{4})"), answer(titles=titles))


def test_a_reported_filter_s_selected_value_is_written_on_its_worksheets() -> None:
    e = with_view(reports=["Season"])
    assert {r["Season"] for r in records(e, answer(filters=season("2026-2027")))} == {"2026-2027"}
    assert "Season" in tb.publisher_fields(e, lambda url: raw(url, answer(filters=season("2026-2027"))))


@pytest.mark.parametrize(
    "filters",
    [(), season("2026-2027", ("Title",)), (*season("2025-2026"), *season("2026-2027"))],
    ids=["nothing selected", "not applied to the sheet", "two values"],
)
def test_a_reported_filter_that_says_no_one_value_reads_nothing(
    filters: tuple[tuple[str, str, tuple[str, ...]], ...],
) -> None:
    with pytest.raises(tb.TableauLayoutError):
        records(with_view(reports=["Season"]), answer(filters=filters))


@pytest.mark.parametrize(
    "settings",
    [
        {"once": True},
        {"reports": ["Season", "Season"]},
        {"reports": ["Season"], "filters": {"Season": ["a"]}},
        {"reports": ["period"]},
        {"period": "All", "period_text": "(.*)"},
        {"period_text": "no group"},
    ],
)
def test_contradicting_settings_are_refused_when_the_catalog_loads(settings: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        TableauView.model_validate({"view": "V", "worksheets": {"S": "a" * 64}, **settings})


def view(name: str, **kw: Any) -> TableauView:
    return TableauView.model_validate({"view": name, "worksheets": {"Map": "a" * 64}, **kw})


CURRENT = view("Main", reports=["Season"])
EARLIER = view("Main", filters={"Season": ["2024", "2025"]}, once=True)


def test_a_live_read_opens_no_view_read_once() -> None:
    sheets = tb.read_worksheets(answer())
    layout = {"Map": sheets["Map"].layout_hash}
    current = view("Main").model_copy(update={"worksheets": layout})
    earlier = EARLIER.model_copy(update={"worksheets": layout})
    base = entry(layout)
    spec = base.source.tableau
    assert spec is not None
    source = base.source.model_copy(update={"tableau": spec.model_copy(update={"views": [current, earlier]})})
    e = base.model_copy(update={"source": source})
    asked: list[str] = []

    def get(url: str) -> RawFetch:
        asked.append(url)
        return raw(url, answer())

    list(tb.pages(e, get, live=True))
    tb.publisher_fields(e, get)
    assert len(asked) == 2 and not any("Season" in u for u in asked)


def row(season: str, view: str = "Main", cases: str = "1") -> dict[str, str]:
    return {"view": view, "Season": season, "cases": cases}


def test_a_view_read_once_is_read_until_every_value_s_address_was_fetched() -> None:
    views = [CURRENT, EARLIER]
    assert history.views_to_read(views, [], address) == views
    assert history.views_to_read(views, ["Main?Season=2024"], address) == views  # one value still missing
    assert history.views_to_read(views, ["Main?Season=2024", "Main?Season=2025"], address) == [CURRENT]


def test_a_season_read_once_is_not_counted_as_dropped_by_the_dashboard() -> None:
    week = {**row("2026"), "week": "2"}
    reads = [
        history.Read("2026-01-01", [row("2024"), row("2026"), week]),
        history.Read("2026-01-08", [row("2026", cases="2")]),
    ]
    rule = History(read_every_days=7, key=["view", "Season", "week"], keep="latest_of_each")
    served = history.serve(rule, reads, [CURRENT, EARLIER])
    assert len(served.rows) == 3
    assert served.dropped == 1  # the 2026 week the page no longer lists; 2024 is only behind the filter
    assert history.serve(rule, reads).dropped == 2


def test_a_read_stored_before_a_field_was_written_holds_it_empty() -> None:
    rule = History(
        read_every_days=7, key=["view", "Visit Type"], keep="latest_of_each", added_fields=["Visit Type"]
    )
    served = history.serve(rule, [history.Read("2026-01-01", [{"view": "Main"}])])
    assert served.rows[0]["Visit Type"] is None


DATED = History(
    read_every_days=7, key=["view", "week"], keep="latest_of_each", added_fields=["Season", "Axis"]
)


@pytest.mark.parametrize(("figure", "revised"), [("1", 0), ("2", 1)])
def test_a_field_the_registry_began_to_write_is_not_a_revision(figure: str, revised: int) -> None:
    before = history.Read("2026-01-01", [{"view": "Main", "week": "1", "cases": "1"}])
    after = history.Read(
        "2026-01-08", [{"view": "Main", "week": "1", "cases": figure, "Season": "2026", "Axis": "Percent"}]
    )
    assert history.serve(DATED, [before, after]).revised == revised


def address(name: str, chosen: Any) -> str:
    return f"{name}?" + "&".join(f"{k}={v}" for k, v in chosen.items())


def test_a_season_listed_after_the_page_moved_on_is_read_once_more() -> None:
    listed = view("Main", filters={"Season": ["2025", "2026"]}, once=True)
    weekly = ["Main?"]  # the current season's own reads never used the filter
    assert history.views_to_read([CURRENT, listed], [*weekly, "Main?Season=2025"], address) == [
        CURRENT,
        listed,
    ]
    both = ["Main?Season=2025", "Main?Season=2026"]
    assert history.views_to_read([CURRENT, listed], both, address) == [CURRENT]


def test_a_season_that_ended_and_is_listed_nowhere_is_named() -> None:
    stored = [row("2024"), row("2026")]
    assert history.unlisted([CURRENT, EARLIER], stored, [row("2027")]) == ["2026"]
    assert history.unlisted([CURRENT, EARLIER], stored, [row("2026")]) == []
