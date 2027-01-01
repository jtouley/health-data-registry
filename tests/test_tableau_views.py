"""A Tableau view's own settings: the period its title states, the value a filter left at its default has selected,
and views of a filter's past values (all on made-up answers)."""

from __future__ import annotations

from typing import Any

import pytest

from health_data_registry import history
from health_data_registry.adapters import tableau as tb
from health_data_registry.registry import CatalogEntry, History, Tableau, TableauView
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
    return with_views(base, [TableauView.model_validate({**spec.views[0].model_dump(), **kw})])


def with_views(base: CatalogEntry, views: list[TableauView]) -> CatalogEntry:
    spec = base.source.tableau
    assert spec is not None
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
        {"each_past": "Season", "reports": ["Season"]},
        {"each_past": "Season", "filters": {"Season": ["a"]}},
        {"each_past": "period"},
        {"each_past": " "},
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
PAST = view("Main", each_past="Season")


def test_past_values_need_an_earlier_view_that_reports_the_filter() -> None:
    with pytest.raises(ValueError, match="earlier view"):
        Tableau.model_validate({"views": [PAST.model_dump(), CURRENT.model_dump()]})


SEASONS = ["2024", "2025", "2026"]


def seasons_answer(url: str, current: str = "2026", sheets: bool = True) -> bytes:
    asked = url.split("Season=")[1].split("&")[0] if "Season=" in url else current
    listed = tuple(("Season", v, ("Map",), v == asked) for v in sorted({*SEASONS, current}))
    return boot({"Map": SHEET} if sheets else {"Other": SHEET}, DATA, filters=listed)


def past_entry() -> CatalogEntry:
    layout = {"Map": tb.read_worksheets(answer())["Map"].layout_hash}
    return with_views(entry(layout), [v.model_copy(update={"worksheets": layout}) for v in (CURRENT, PAST)])


def asked_by(e: CatalogEntry, current: str = "2026", **kw: Any) -> list[str]:
    asked: list[str] = []

    def get(url: str) -> RawFetch:
        asked.append(url.split("?")[1].split("Season=")[-1] if "Season=" in url else "")
        return raw(url, seasons_answer(url, current))

    list(tb.pages(e, get, **kw))
    return asked


def held(e: CatalogEntry, *seasons: str) -> CatalogEntry:
    spec = e.source.tableau
    assert spec is not None
    urls = [tb.view_url(e, "Main", {"Season": s}) for s in seasons]
    return e.model_copy(update={"source": e.source.model_copy(update={"tableau": spec.holding(urls)})})


def test_every_season_the_dashboard_lists_but_its_current_one_is_read() -> None:
    assert asked_by(past_entry()) == ["", "2024", "2025"]


def test_a_season_a_stored_read_fetched_is_not_read_again() -> None:
    assert asked_by(held(past_entry(), "2024", "2025")) == [""]


def test_a_season_that_just_ended_is_read_once_more() -> None:
    e = held(past_entry(), "2024")
    assert asked_by(e) == ["", "2025"]
    assert asked_by(held(e, "2024", "2025"), current="2027") == ["", "2026"]


def test_a_live_read_and_the_drift_check_open_no_past_season() -> None:
    assert asked_by(past_entry(), live=True) == [""]
    asked: list[str] = []

    def get(url: str) -> RawFetch:
        asked.append(url)
        return raw(url, seasons_answer(url))

    tb.publisher_fields(past_entry(), get)
    assert len(asked) == 1


def test_a_past_season_the_dashboard_draws_no_chart_for_has_no_rows() -> None:
    def get(url: str) -> RawFetch:
        return raw(url, seasons_answer(url, sheets="Season=2024" not in url))

    got = [r["Season"] for page in tb.pages(past_entry(), get) for r in page.records]
    assert set(got) == {"2025", "2026"}


def row(season: str | None, view: str = "Main", cases: str = "1") -> dict[str, str | None]:
    return {"view": view, "Season": season, "cases": cases}


def test_a_past_season_is_not_counted_as_dropped_by_the_dashboard() -> None:
    week = {**row("2026"), "week": "2"}
    reads = [
        history.Read("2026-01-01", [row("2024"), row("2026"), week]),
        history.Read("2026-01-08", [row("2026", cases="2")]),
    ]
    rule = History(read_every_days=7, key=["view", "Season", "week"], keep="latest_of_each")
    served = history.serve(rule, reads, [CURRENT, PAST])
    assert len(served.rows) == 3
    assert served.dropped == 1  # the 2026 week the page no longer lists; 2024 is only behind the filter
    assert history.serve(rule, reads).dropped == 2


def test_a_read_stored_before_a_field_was_written_holds_it_empty_or_as_declared() -> None:
    rule = History(
        read_every_days=7,
        key=["view", "Visit Type"],
        keep="latest_of_each",
        added_fields=["Visit Type", "Axis"],
        earlier_values={"Visit Type": "visits"},
    )
    served = history.serve(rule, [history.Read("2026-01-01", [{"view": "Main"}])])
    assert (served.rows[0]["Visit Type"], served.rows[0]["Axis"]) == ("visits", None)


DATED = History(
    read_every_days=7,
    key=["view", "Season", "week"],
    keep="latest_of_each",
    added_fields=["Season", "Axis"],
)


@pytest.mark.parametrize(("figure", "revised"), [("1", 0), ("2", 1)])
def test_a_row_stored_before_its_season_was_is_one_row_and_only_a_new_figure_revises_it(
    figure: str, revised: int
) -> None:
    before = history.Read("2026-01-01", [{"view": "Main", "week": "1", "cases": "1"}])
    after = history.Read(
        "2026-01-08", [{"view": "Main", "week": "1", "cases": figure, "Season": "2026", "Axis": "Percent"}]
    )
    served = history.serve(DATED, [before, after])
    assert [(r["Season"], r["cases"]) for r in served.rows] == [("2026", figure)]
    assert served.revised == revised


@pytest.mark.parametrize("axis", ["Percent", "Share"])
def test_an_added_field_that_changes_never_revises_a_row(axis: str) -> None:
    reads = [
        history.Read(day, [{"view": "Main", "week": "1", "cases": "1", "Season": "2026", "Axis": a}])
        for day, a in (("2026-01-01", "Percent"), ("2026-01-08", axis))
    ]
    assert history.serve(DATED, reads).revised == 0


def test_a_week_in_two_seasons_keeps_a_row_for_each() -> None:
    before = history.Read("2026-01-01", [{"view": "Main", "week": "1", "cases": "1"}])
    rows = [{"view": "Main", "week": "1", "cases": "1", "Season": s} for s in ("2025", "2026")]
    served = history.serve(DATED, [before, history.Read("2026-01-08", rows)])
    assert [r["Season"] for r in served.rows] == ["2025", "2026"]
