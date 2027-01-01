"""The Tableau adapter on tiny hand-written bootstrapSession answers (synthetic values, real structure)."""

from __future__ import annotations

import hashlib
import json
from typing import Any

import duckdb
import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from health_data_registry import adapters
from health_data_registry.adapters import Page, pages, publisher_fields
from health_data_registry.adapters import tableau as tb
from health_data_registry.adapters.row_guard import RowLevelRefused
from health_data_registry.fetch import FetchRefused
from health_data_registry.live import LiveProvenance, load_live
from health_data_registry.registry import CatalogEntry, TableauView, load_registry
from health_data_registry.store import RawFetch
from tests.tableau_helpers import DATA, as_synthetic, boot, col, entry, pane, raw

YEARLY = {
    "vizDataColumns": [
        col(None, None, [0], [0]),  # Tableau's tuple id: no caption, never read
        col("YEAR(Year)", "integer", [0], [1]),
        col("Location", "cstring", [0], [2]),
        col("SUM(Cases)", "integer", [0], [3]),
        col("SUM(Rate)", "real", [0], [4]),
    ],
    "paneColumnsList": [
        pane(([], []), ([0, 1, 0], []), ([], [0, 0, -2]), ([], [2, 3, 4]), ([0, 1, 2], [])),
    ],
}
# A count kept as text by the dashboard, suppressed in one row
SUPPRESSED = {
    "vizDataColumns": [
        col("Age Range", "cstring", [0], [0]),
        col("AGG(Count Suppressed)", "cstring", [0], [1]),
    ],
    "paneColumnsList": [pane(([], [0, 1]), ([], [2, 3]))],
}
# A label that looks like a marker ("< 20" age band) is a label: never flagged
LABELS = {
    "vizDataColumns": [col("Age Range", "cstring", [0], [0])],
    "paneColumnsList": [pane(([2], [2]))],
}
TIMESTAMP = {
    "vizDataColumns": [col("DAY(Date_Updated)", "cstring", [0], [0])],
    "paneColumnsList": [pane(([], [4]))],
}
PERSONS = {
    "vizDataColumns": [col("Age", "integer", [0], [0]), col("Sex", "cstring", [0], [1])],
    "paneColumnsList": [pane(([2, 3], []), ([], [0, 1]))],
}


def test_yearly_worksheet_is_read_as_published() -> None:
    ws = tb.read_worksheets(boot({"TByear": YEARLY}))["TByear"]
    assert [c.caption for c in ws.columns] == ["YEAR(Year)", "Location", "SUM(Cases)", "SUM(Rate)"]
    assert ws.records == (
        {"YEAR(Year)": 2019, "Location (alias)": "Detroit", "SUM(Cases) (alias)": 120, "SUM(Rate)": 1500.5},
        {"YEAR(Year)": 2020, "Location (alias)": "Detroit", "SUM(Cases) (alias)": 95, "SUM(Rate)": 1484.25},
        # a negative alias index points into the string list (-2 -> "Michigan")
        {"YEAR(Year)": 2019, "Location (alias)": "Michigan", "SUM(Cases) (alias)": 40, "SUM(Rate)": 505.75},
    )


def test_suppressed_count_is_kept_as_a_flag_never_a_number() -> None:
    ws = tb.read_worksheets(boot({"Age": SUPPRESSED}))["Age"]
    assert ws.records[0] == {
        "Age Range (alias)": "Detroit", "AGG(Count Suppressed) (alias)": None, "AGG(Count Suppressed) flag": "<6"
    }  # fmt: skip
    assert ws.records[1] == {"Age Range (alias)": "Michigan", "AGG(Count Suppressed) (alias)": "12"}


def test_suppressed_value_field_is_emptied_with_its_alias() -> None:
    rec = tb._flag_suppressed({"SUM(Cases)": "<6", "SUM(Cases) (alias)": "<6", "SUM(Rate)": 3.5})
    assert rec == {"SUM(Cases)": None, "SUM(Cases) (alias)": None, "SUM(Cases) flag": "<6", "SUM(Rate)": 3.5}


def test_suppressed_alias_empties_a_numeric_value_too() -> None:
    # The number behind a "<6" is the count the publisher hid: it is never kept (hard rule 4).
    rec = tb._flag_suppressed({"SUM(Cases)": 3, "SUM(Cases) (alias)": "<6"})
    assert rec == {"SUM(Cases)": None, "SUM(Cases) (alias)": None, "SUM(Cases) flag": "<6"}


def test_a_suppressed_value_empties_its_alias_too() -> None:
    rec = tb._flag_suppressed({"SUM(Cases)": "<6", "SUM(Cases) (alias)": "3"})
    assert rec == {"SUM(Cases)": None, "SUM(Cases) (alias)": None, "SUM(Cases) flag": "<6"}


def test_a_label_that_looks_like_a_marker_stays_a_label() -> None:
    ws = tb.read_worksheets(boot({"Ages": LABELS}, {"cstring": ["a", "b", "< 20"]}))["Ages"]
    assert ws.records == ({"Age Range": "< 20", "Age Range (alias)": "< 20"},)


@pytest.mark.parametrize("marker", ["<6", "< 6", "<11", ">=5", "≤5", " <6 ", "<0.5"])
def test_suppression_markers(marker: str) -> None:
    assert tb.SUPPRESSED.match(marker)


@pytest.mark.parametrize("value", ["6", "Detroit", "<", "<six", "6<", "1,204"])
def test_not_suppression_markers(value: str) -> None:
    assert not tb.SUPPRESSED.match(value)


def test_layout_hash_follows_the_columns() -> None:
    ws = tb.read_worksheets(boot({"TByear": YEARLY}))["TByear"]
    text = json.dumps([["YEAR(Year)", "integer"], ["Location", "cstring"], ["SUM(Cases)", "integer"],
                       ["SUM(Rate)", "real"]], separators=(",", ":"))  # fmt: skip
    assert ws.layout_hash == hashlib.sha256(text.encode()).hexdigest()
    renamed = json.loads(json.dumps(YEARLY))
    renamed["vizDataColumns"][3]["fieldCaption"] = "SUM(Case Count)"
    assert tb.read_worksheets(boot({"TByear": renamed}))["TByear"].layout_hash != ws.layout_hash


def test_worksheets_without_data_are_left_out() -> None:
    empty = {"vizDataColumns": [col("Logo", "cstring", [0], [0])], "paneColumnsList": [pane(([], []))]}
    assert set(tb.read_worksheets(boot({"Logo": empty, "Stamp": TIMESTAMP}))) == {"Stamp"}


def test_a_column_in_two_panes_is_read_in_both() -> None:
    two = {
        "vizDataColumns": [
            col("YEAR(Year)", "integer", [0, 1], [0, 0]),
            col("SUM(Cases)", "integer", [1], [1]),
        ],
        "paneColumnsList": [pane(([0], [])), pane(([1], []), ([2], []))],
    }
    ws = tb.read_worksheets(boot({"Two": two}))["Two"]
    assert ws.records == ({"YEAR(Year)": 2019}, {"YEAR(Year)": 2020, "SUM(Cases)": 120})


def test_a_mark_with_no_value_reads_as_empty_not_as_an_error() -> None:
    # A mark the map can't place: its latitude's index points at Tableau's own "%null%" text (Michigan's school map).
    data = {"real": [44.5], "cstring": ["%null%", "", "Detroit"]}
    sheet = {"vizDataColumns": [col("Latitude", "real", [0], [0])],
             "paneColumnsList": [pane(([0, -1], [0, -2]))]}  # fmt: skip
    ws = tb.read_worksheets(boot({"Map": sheet}, data))["Map"]
    assert [r["Latitude"] for r in ws.records] == [44.5, None]
    # Any other text in a number's place is still refused: it isn't a value the field can hold.
    sheet["paneColumnsList"] = [pane(([0, -3], [0, -3]))]
    with pytest.raises(tb.TableauLayoutError, match="outside the data dictionary"):
        tb.read_worksheets(boot({"Map": sheet}, data))


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (b"", "empty"),
        (b"<html>", "no <length>; prefix"),
        (b"50;{}", "cut short"),
        (b"3;{x}", "not valid JSON"),
        (b"2;[]", "not a JSON object"),
    ],
)
def test_not_a_bootstrap_session(body: bytes, message: str) -> None:
    with pytest.raises(tb.TableauLayoutError, match=message):
        tb.split_chunks(body)


def test_split_chunks_reads_text_and_bytes_alike() -> None:
    assert tb.split_chunks('2;{}7;{"a":1}') == tb.split_chunks(b'2;{}7;{"a":1}') == [{}, {"a": 1}]


def test_ragged_pane_is_refused() -> None:
    ragged = {
        "vizDataColumns": [col("A", "integer", [0], [0]), col("B", "integer", [0], [1])],
        "paneColumnsList": [pane(([0, 1], []), ([2], []))],
    }
    with pytest.raises(tb.TableauLayoutError, match="different lengths"):
        tb.read_worksheets(boot({"R": ragged}))


def test_index_outside_the_dictionary_is_refused() -> None:
    bad = {"vizDataColumns": [col("A", "integer", [0], [0])], "paneColumnsList": [pane(([99], []))]}
    with pytest.raises(tb.TableauLayoutError, match="outside the data dictionary"):
        tb.read_worksheets(boot({"B": bad}))


def test_column_pointing_past_its_pane_is_refused() -> None:
    bad = {"vizDataColumns": [col("A", "integer", [0], [3])], "paneColumnsList": [pane(([0], []))]}
    with pytest.raises(tb.TableauLayoutError, match="past its pane"):
        tb.read_worksheets(boot({"B": bad}))


def test_segments_are_joined_in_numeric_order() -> None:
    second = {"secondaryInfo": {"presModelMap": {"dataDictionary": {"presModelHolder": {
        "genDataDictionaryPresModel": {"dataSegments": {
            "10": {"dataColumns": [{"dataType": "integer", "dataValues": [3]}]},
            "2": {"dataColumns": [{"dataType": "integer", "dataValues": [2]}]},
        }}}}}}}  # fmt: skip
    assert tb._data_dictionary([second]) == {"integer": [2, 3]}


# --------------------------------------------------------------------------------------------- pages


YEARLY_HASH = tb.read_worksheets(boot({"TByear": YEARLY}))["TByear"].layout_hash


def serve(body: bytes, seen: list[str] | None = None) -> Any:
    def get(url: str) -> RawFetch:
        if seen is not None:
            seen.append(url)
        return raw(url, body)

    return get


def test_pages_read_the_catalogued_worksheets_with_their_layout() -> None:
    seen: list[str] = []
    got = list(
        pages(entry({"TByear": YEARLY_HASH}), serve(boot({"TByear": YEARLY, "Stamp": TIMESTAMP}), seen))
    )
    assert seen == ["https://dash.example.gov/views/Toy/TB?:embed=y&:showVizHome=no"]
    (page,) = got
    assert isinstance(page, Page) and page.layout == {"TB/TByear": YEARLY_HASH}
    assert len(page.records) == 3 and all(
        r["view"] == "TB" and r["worksheet"] == "TByear" for r in page.records
    )


def test_a_declared_period_is_written_on_every_row() -> None:
    """A view with no date on any chart: the catalog's own word for its period is metadata on each row, and a
    publisher field the contract may read; a view that declares none carries no such field."""
    e = entry({"TByear": YEARLY_HASH}, period="All Time")
    (page,) = pages(e, serve(boot({"TByear": YEARLY})))
    assert {r["period"] for r in page.records} == {"All Time"}
    assert "period" in publisher_fields(e, serve(boot({"TByear": YEARLY})))
    (plain,) = pages(entry({"TByear": YEARLY_HASH}), serve(boot({"TByear": YEARLY})))
    assert not any("period" in r for r in plain.records)


def test_pages_keep_only_the_fields_asked_for_and_stop_at_max_rows() -> None:
    e = entry({"TByear": YEARLY_HASH}, views=("TB", "TB2"))
    got = list(tb.pages(e, serve(boot({"TByear": YEARLY})), max_rows=4, fields=["worksheet", "SUM(Rate)"]))
    assert [len(p.records) for p in got] == [3, 1]
    assert got[0].records[0] == {"worksheet": "TByear", "SUM(Rate)": 1500.5}
    assert list(tb.pages(e, serve(boot({"TByear": YEARLY})), max_rows=0))[0].records == []


def test_max_rows_stops_opening_views_once_used_up() -> None:
    seen: list[str] = []
    e = entry({"TByear": YEARLY_HASH}, views=("TB", "TB2", "TB3"))
    got = list(tb.pages(e, serve(boot({"TByear": YEARLY}), seen), max_rows=2))
    assert [len(p.records) for p in got] == [2] and len(seen) == 1
    seen.clear()
    assert [len(p.records) for p in tb.pages(e, serve(boot({"TByear": YEARLY}), seen), max_rows=3)] == [3]
    assert len(seen) == 1
    seen.clear()
    assert [len(p.records) for p in tb.pages(e, serve(boot({"TByear": YEARLY}), seen), max_rows=4)] == [3, 1]
    assert len(seen) == 2


SMALL = {  # a yearly chart whose count is shown as "<6" on one mark (alias), with the number behind it
    "vizDataColumns": [col("YEAR(Year)", "integer", [0], [0]), col("SUM(Cases)", "integer", [0], [1])],
    "paneColumnsList": [pane(([0, 1], []), ([4, 5], [-3, -4]))],
}
SMALL_DATA = {"integer": [2019, 2020, 120, 95, 40, 3], "cstring": ["Detroit", "Michigan", "<6", "12"]}
SMALL_HASH = tb.read_worksheets(boot({"S": SMALL}, SMALL_DATA))["S"].layout_hash


def test_a_flag_is_kept_whenever_its_field_is_read() -> None:
    e = entry({"S": SMALL_HASH})
    body = boot({"S": SMALL}, SMALL_DATA)
    (page,) = tb.pages(e, serve(body), fields=["SUM(Cases) (alias)", "SUM(Cases) flag", "YEAR(Year)"])
    assert page.records == [
        {"YEAR(Year)": 2019, "SUM(Cases) (alias)": None, "SUM(Cases) flag": "<6"},
        {"YEAR(Year)": 2020, "SUM(Cases) (alias)": "12"},
    ]


@pytest.mark.parametrize("field", ["SUM(Cases)", "SUM(Cases) (alias)"])
def test_a_page_that_would_drop_a_flag_for_a_field_it_reads_is_refused(field: str) -> None:
    with pytest.raises(tb.TableauLayoutError, match=r"no flag column for it \(SUM\(Cases\) flag\)"):
        list(tb.pages(entry({"S": SMALL_HASH}), serve(boot({"S": SMALL}, SMALL_DATA)), fields=[field]))


def test_a_flag_for_a_field_not_read_is_dropped_quietly() -> None:
    (page,) = tb.pages(entry({"S": SMALL_HASH}), serve(boot({"S": SMALL}, SMALL_DATA)), fields=["YEAR(Year)"])
    assert page.records == [{"YEAR(Year)": 2019}, {"YEAR(Year)": 2020}]


def test_a_redesigned_worksheet_stops_the_load() -> None:
    with pytest.raises(tb.TableauLayoutError, match="redesigned"):
        list(tb.pages(entry({"TByear": "0" * 64}), serve(boot({"TByear": YEARLY}))))


def test_a_missing_worksheet_stops_the_load() -> None:
    with pytest.raises(tb.TableauLayoutError, match="no longer has the worksheet"):
        list(tb.pages(entry({"Gone": YEARLY_HASH}), serve(boot({"TByear": YEARLY}))))


def test_a_person_level_worksheet_is_never_read() -> None:
    h = tb.read_worksheets(boot({"Cases": PERSONS}))["Cases"].layout_hash
    got = list(tb.pages(entry({"Cases": h}), serve(boot({"Cases": PERSONS}))))
    with pytest.raises(
        RowLevelRefused
    ):  # the guard every page goes through reads each worksheet by its captions
        [adapters.guard_page("toy", page, live=True) for page in got]
    assert all(adapters.guard_page("toy", page).person_level for page in got)


def test_publisher_fields_lists_the_catalogued_worksheets_fields() -> None:
    fields = publisher_fields(
        entry({"TByear": YEARLY_HASH, "Gone": YEARLY_HASH}), serve(boot({"TByear": YEARLY}))
    )
    assert fields == {
        "view",
        "worksheet",
        "YEAR(Year)",
        "Location (alias)",
        "SUM(Cases) (alias)",
        "SUM(Rate)",
        # an aggregated field's flag: written whenever the dashboard shows it suppressed
        "SUM(Cases) flag",
        "SUM(Rate) flag",
    }


# Tableau's own field for several measures on one chart is captioned "Measure Values", with no aggregation in
# the name; it appears twice here, beside the "Measure Names" labels (one of which looks like a marker)
MEASURES = {
    "vizDataColumns": [
        col("Measure Names", "cstring", [0], [0]),
        col("Measure Values", "real", [0], [1]),
        col("Measure Values", "real", [0], [2]),
    ],
    "paneColumnsList": [pane(([], [0, 1]), ([0, 1], [-3, -4]), ([2, 1], []))],
}
MEASURES_DATA: dict[str, list[Any]] = {"real": [1.5, 2.5, 3.5], "cstring": ["< 20", "All", "<6", "2.5"]}


def test_measure_values_is_read_as_an_aggregated_field() -> None:
    first, second = tb.read_worksheets(boot({"S": MEASURES}, MEASURES_DATA))["S"].records
    assert first == {
        "Measure Names (alias)": "< 20",  # a label, never a suppressed count
        "Measure Values": None,
        "Measure Values (alias)": None,
        "Measure Values flag": "<6",
        "Measure Values #2": 3.5,
    }
    assert second["Measure Values"] == 2.5 and "Measure Values flag" not in second


@pytest.mark.parametrize("field", ["Measure Values", "Measure Values (alias)", "Measure Values #2 (alias)"])
def test_every_form_of_measure_values_is_flagged(field: str) -> None:
    base = field.removesuffix(" (alias)")
    got = tb._flag_suppressed({base: 4, field: "<16"})
    assert got[base] is None and got[field] is None and got[base + " flag"] == "<16"


def test_the_measure_values_flag_is_served_before_any_marker_appears() -> None:
    hashed = tb.read_worksheets(boot({"S": MEASURES}, MEASURES_DATA))["S"].layout_hash
    plain: dict[str, list[Any]] = {"real": [1.5, 2.5, 3.5], "cstring": ["< 20", "All", "1.5", "2.5"]}
    served = publisher_fields(entry({"S": hashed}), serve(boot({"S": MEASURES}, plain)))
    assert {f for f in served if f.endswith(" flag")} == {"Measure Values flag", "Measure Values #2 flag"}


def test_a_marked_measure_values_cell_reaches_the_contracts_flag_column() -> None:
    sheet = {
        "vizDataColumns": [
            col("Measure Names", "cstring", [0], [0]),
            col("DAY(Week Ending)", "cstring", [0], [1]),
            col("Measure Values", "real", [0], [2]),
        ],
        # the second mark has no value (the %null% marker) and the text "<16"
        "paneColumnsList": [pane(([], [0, 1]), ([2, 2], []), ([0, -6], [-4, -5]))],
    }
    data: dict[str, list[Any]] = {
        "real": [10.0],
        "cstring": ["COVID-19", "Influenza", "2026-01-03 00:00:00", "10.0%", "<16", "%null%"],
    }
    body = boot({"S Sum": sheet}, data)
    ds = as_synthetic(load_registry().get("mdhhs_resp_ed_overall"), body)
    wanted = [c.source_field for c in ds.contract.columns]
    (page,) = tb.pages(ds.entry, serve(body), fields=wanted)
    records = [
        {k: None if v is None else str(v) for k, v in r.items()} for r in page.records
    ]  # as a live read
    con = duckdb.connect(":memory:")
    staged = load_live(con, ds, records, provenance=LiveProvenance("live-toy", ("a" * 64,)))
    assert con.execute(f"SELECT share, share_flag, share_shown FROM {ds.id} ORDER BY illness").fetchall() == [
        (10.0, None, "10.0%"),
        (None, "<16", None),
    ]
    status = {r["test"]: r["status"] for r in staged.quality.as_dict()["results"]}
    assert status["empty_figure_only_where_flagged"] == status["no_figure_beside_its_mark"] == "pass"


def test_view_url_never_names_a_workbook_file() -> None:
    url = tb.view_url(entry({"TByear": YEARLY_HASH}), "TB")
    assert url.startswith("https://dash.example.gov/views/Toy/TB?") and ".twb" not in url


@given(st.lists(st.integers(min_value=0, max_value=10_000), min_size=1, max_size=30))
def test_counts_round_trip_unchanged(counts: list[int]) -> None:
    sheet = {
        "vizDataColumns": [col("SUM(Cases)", "integer", [0], [0])],
        "paneColumnsList": [pane((list(range(len(counts))), []))],
    }
    ws = tb.read_worksheets(boot({"S": sheet}, {"integer": counts}))["S"]
    assert [r["SUM(Cases)"] for r in ws.records] == counts


# A daily count the chart plots as a number, with a tooltip that shows it as "<16" on the same mark
CURVE = {
    "vizDataColumns": [
        col("YEAR(Year)", "integer", [0], [0]),
        col("AGG(Case Count)", "integer", [0], [1]),
        col("AGG(Tooltip Cases)", "cstring", [0], [2]),
    ],
    "paneColumnsList": [pane(([0, 1], []), ([2, 5], []), ([], [2, 3]))],
}
CURVE_DATA = {"integer": [2019, 2020, 120, 95, 40, 3], "cstring": ["Detroit", "Michigan", "<16", "12"]}
CURVE_HASH = tb.read_worksheets(boot({"Curve": CURVE}, CURVE_DATA))["Curve"].layout_hash


def test_a_count_shown_suppressed_on_its_mark_is_never_read_as_a_number() -> None:
    e = entry({"Curve": CURVE_HASH}, suppressed_by={"AGG(Case Count)": "AGG(Tooltip Cases)"})
    (page,) = tb.pages(e, serve(boot({"Curve": CURVE}, CURVE_DATA)))
    first, second = page.records
    assert first["AGG(Case Count)"] is None and first["AGG(Case Count) flag"] == "<16"
    assert second["AGG(Case Count)"] == 3 and "AGG(Case Count) flag" not in second
    assert "AGG(Case Count) flag" in tb.publisher_fields(e, serve(boot({"Curve": CURVE}, CURVE_DATA)))


def _curve_marked(mark: str) -> tuple[CatalogEntry, Any]:
    data = {**CURVE_DATA, "cstring": ["Detroit", "Michigan", mark, "12"]}
    e = entry(
        {"Curve": CURVE_HASH},
        suppressed_by={"AGG(Case Count)": "AGG(Tooltip Cases)"},
        suppression_words=["HIDDEN"],
    )
    return e, serve(boot({"Curve": CURVE}, data))


@pytest.mark.parametrize("mark", ["HIDDEN", "hidden", " Hidden ", "<16"])
def test_a_declared_mark_stores_the_figure_empty_whatever_its_case(mark: str) -> None:
    e, get = _curve_marked(mark)
    (page,) = tb.pages(e, get)
    first, second = page.records
    assert first["AGG(Case Count)"] is None and first["AGG(Case Count) flag"] == mark.strip()
    assert first["AGG(Tooltip Cases) (alias)"] is None and first["AGG(Tooltip Cases) flag"] == mark.strip()
    assert second["AGG(Case Count)"] == 3 and "AGG(Case Count) flag" not in second


@pytest.mark.parametrize("mark", ["HIDEN", "HIDDEN*", "Suppressed", "n/a", "-", "%", "-%", "."])
def test_a_corrected_spelling_or_a_new_word_stops_the_read(mark: str) -> None:
    e, get = _curve_marked(mark)
    with pytest.raises(tb.TableauLayoutError, match="neither a figure nor a mark"):
        list(tb.pages(e, get))


@pytest.mark.parametrize("shown", ["12", "1,234", "3.5", ".5", "-2", "12.5%", " 7 ", "", "%null%"])
def test_a_shown_figure_or_no_value_is_not_a_mark(shown: str) -> None:
    rec = {"AGG(N)": 4, "AGG(T) (alias)": shown}
    assert tb.apply_suppressed_by(rec, {"AGG(N)": "AGG(T)"}, ["HIDDEN"]) == rec


@pytest.mark.parametrize("words", [[], [""], [" HIDDEN"], ["HIDDEN "]])
def test_a_marker_field_needs_declared_words_with_no_padding(words: list[str]) -> None:
    with pytest.raises(ValueError, match="suppression_words"):
        TableauView(
            view="V",
            worksheets={"S": "a" * 64},
            suppressed_by={"AGG(N)": "AGG(T)"},
            suppression_words=words,
        )


def test_without_a_declaration_the_count_is_read_as_published() -> None:
    (page,) = tb.pages(entry({"Curve": CURVE_HASH}), serve(boot({"Curve": CURVE}, CURVE_DATA)))
    assert [r["AGG(Case Count)"] for r in page.records] == [120, 3]
    assert page.records[0]["AGG(Tooltip Cases) flag"] == "<16"
    assert all("AGG(Case Count) flag" not in r for r in page.records)
    # the flag a count would carry if the dashboard suppressed it is served for the drift check either way
    served = tb.publisher_fields(entry({"Curve": CURVE_HASH}), serve(boot({"Curve": CURVE}, CURVE_DATA)))
    assert "AGG(Case Count) flag" in served and "YEAR(Year) flag" not in served


def test_apply_suppressed_by_empties_the_alias_too() -> None:
    rec = {"AGG(N)": 4, "AGG(N) (alias)": 4, "AGG(T) flag": "<6", "Other": 1}
    assert tb.apply_suppressed_by(rec, {"AGG(N)": "AGG(T)"}) == {
        "AGG(N)": None, "AGG(N) (alias)": None, "AGG(N) flag": "<6", "AGG(T) flag": "<6", "Other": 1
    }  # fmt: skip
    only_alias = {"AGG(N) (alias)": 4, "AGG(T) flag": "<6"}
    assert tb.apply_suppressed_by(only_alias, {"AGG(N)": "AGG(T)"}) == {
        "AGG(N) (alias)": None, "AGG(N) flag": "<6", "AGG(T) flag": "<6"
    }  # fmt: skip
    unflagged = {"AGG(N)": 4, "AGG(T) flag": ""}
    assert tb.apply_suppressed_by(unflagged, {"AGG(N)": "AGG(T)"}) == unflagged
    assert tb.apply_suppressed_by(rec, {}) == rec
    other_layer = {"AGG(Avg)": 2.5, "AGG(T) flag": "<6"}  # a mark of another layer: no count to suppress
    assert tb.apply_suppressed_by(other_layer, {"AGG(N)": "AGG(T)"}) == other_layer


@pytest.mark.parametrize("bad", [{"": "AGG(T)"}, {"AGG(N)": " "}, {"AGG(N)": "AGG(N)"}])
def test_suppressed_by_must_name_two_fields(bad: dict[str, str]) -> None:
    with pytest.raises(ValueError, match="suppressed_by"):
        TableauView(view="V", worksheets={"S": "a" * 64}, suppressed_by=bad)


def test_data_in_the_first_chunk_world_update_is_read_too() -> None:
    # Some views carry their data in the first chunk (worldUpdate) rather than in secondaryInfo.
    pm = {
        "dataDictionary": {"presModelHolder": {"genDataDictionaryPresModel": {"dataSegments": {
            "0": {"dataColumns": [{"dataType": k, "dataValues": v} for k, v in DATA.items()]}
        }}}},
        "vizData": {"presModelHolder": {"genPresModelMapPresModel": {"presModelMap": {
            "TByear": {"presModelHolder": {"genVizDataPresModel": {"paneColumnsData": YEARLY}}}
        }}}},
    }  # fmt: skip
    text = json.dumps({"worldUpdate": {"applicationPresModel": {"presModelMap": pm}}})
    ws = tb.read_worksheets(f"{len(text)};{text}")
    assert ws["TByear"].records == tb.read_worksheets(boot({"TByear": YEARLY}))["TByear"].records


def test_a_type_missing_from_the_dictionary_is_a_layout_error() -> None:
    sheet = {"vizDataColumns": [col("SUM(N)", "real", [0], [0])], "paneColumnsList": [pane(([0], []))]}
    with pytest.raises(tb.TableauLayoutError, match="outside the data dictionary"):
        tb.read_worksheets(boot({"S": sheet}, {"integer": [1]}))
    alias = {"vizDataColumns": [col("Place", "cstring", [0], [0])], "paneColumnsList": [pane(([], [-1]))]}
    with pytest.raises(tb.TableauLayoutError, match="outside the data dictionary"):
        tb.read_worksheets(boot({"S": alias}, {"integer": [1]}))


def test_a_column_with_unpaired_pane_indices_is_refused() -> None:
    sheet = {"vizDataColumns": [col("SUM(N)", "integer", [0, 1], [0])], "paneColumnsList": [pane(([0], []))]}
    with pytest.raises(ValueError):
        tb.read_worksheets(boot({"S": sheet}))


def test_view_url_joins_a_base_with_a_trailing_slash() -> None:
    e = entry({"TByear": YEARLY_HASH})
    e = e.model_copy(
        update={"source": e.source.model_copy(update={"api_url": "https://dash.example.gov/views/Toy/"})}
    )
    assert tb.view_url(e, "TB") == "https://dash.example.gov/views/Toy/TB?:embed=y&:showVizHome=no"


def test_suppressed_by_accepts_two_different_fields() -> None:
    v = TableauView(
        view="V", worksheets={"S": "a" * 64}, suppressed_by={"AGG(N)": "AGG(T)"}, suppression_words=["<16"]
    )
    assert v.suppressed_by == {"AGG(N)": "AGG(T)"}


@pytest.mark.parametrize(
    "pair", [{"AGG(Case Count)": "AGG(Tooltip Cazes)"}, {"AGG(Case Cont)": "AGG(Tooltip Cases)"}]
)
def test_a_misspelled_suppression_field_stops_the_load(pair: dict[str, str]) -> None:
    """It would otherwise read as "nothing suppressed" and serve the number the dashboard hides (hard rule 4)."""
    e = entry({"Curve": CURVE_HASH}, suppressed_by=pair)
    with pytest.raises(tb.TableauLayoutError, match="reads suppression from"):
        list(tb.pages(e, serve(boot({"Curve": CURVE}, CURVE_DATA))))


# ------------------------------------------------------------------ filters, what the data shows, which marks are read


def _view(**kw: Any) -> TableauView:
    return TableauView.model_validate({"view": "Outbreaks", "worksheets": {"Map": "0" * 64}, **kw})


def _map_answer(
    year: str = "2025", *, selected: tuple[tuple[str, str, tuple[str, ...]], ...] | None = None
) -> bytes:
    """A map drawing its two places twice: a county layer (with State) and a marker layer (without)."""
    sheet = {
        "vizDataColumns": [
            col("State", "cstring", [0], [0]),
            col("County", "cstring", [0, 1], [1, 0]),
            col("AGG(Year title heading)", "cstring", [0, 1], [2, 1]),
            col("SUM(Cases)", "integer", [0, 1], [3, 2]),
        ],
        "paneColumnsList": [
            pane(([], [-1, -1]), ([], [-2, -3]), ([], [-4, -4]), ([0, 1], [])),
            pane(([], [-2]), ([], [-4]), ([0], [])),
        ],
    }
    data = {"integer": [7, 0], "cstring": ["Michigan", "Kent", "Wayne", year]}
    return boot(
        {"Map": sheet}, data, filters=(("Year (str)", year, ("Map",)),) if selected is None else selected
    )


def _filtered_entry(body: bytes, **kw: Any) -> CatalogEntry:
    sheets = tb.read_worksheets(body)
    base = entry({"Map": sheets["Map"].layout_hash}, views=("Outbreaks",))
    spec = base.source.tableau
    assert spec is not None
    view = TableauView.model_validate({**spec.views[0].model_dump(), **kw})
    source = base.source.model_copy(update={"tableau": spec.model_copy(update={"views": [view]})})
    return base.model_copy(update={"source": source})


FILTERED = {
    "filters": {"Year (str)": ["2025"]},
    "shows": {"AGG(Year title heading) (alias)": "Year (str)"},
    "only_marks": {"Map": {"State (alias)": "Michigan"}},
}


def test_a_view_s_filter_goes_in_its_address_and_one_layer_of_a_map_is_read() -> None:
    body = _map_answer()
    asked: list[str] = []
    e = _filtered_entry(body, **FILTERED)
    (page,) = tb.pages(e, lambda url: (asked.append(url), raw(url, body))[1])
    assert asked == [
        "https://dash.example.gov/views/Toy/Outbreaks?:embed=y&:showVizHome=no&Year%20(str)=2025"
    ]
    got = [(r["County (alias)"], r["Year (str)"]) for r in page.records]
    assert got == [("Kent", "2025"), ("Wayne", "2025")]


def test_each_declared_filter_value_is_read_and_kept_on_its_rows() -> None:
    e = _filtered_entry(_map_answer(), filters={"Visit Type": ["A & B", "C"], "Season": ["2024-25"]}, shows={},
                        only_marks={})  # fmt: skip
    asked: list[str] = []

    def get(url: str) -> RawFetch:
        asked.append(url)
        kind = "C" if url.endswith("Visit%20Type=C&Season=2024-25") else "A & B"
        on = (("Visit Type", kind, ("Map",)), ("Season", "2024-25", ("Map",)))
        return raw(url, _map_answer(selected=on))

    got = list(tb.pages(e, get))
    assert [u.split("showVizHome=no")[1] for u in asked] == [
        "&Visit%20Type=A%20%26%20B&Season=2024-25",
        "&Visit%20Type=C&Season=2024-25",
    ]
    assert [p.records[0]["Visit Type"] for p in got] == ["A & B", "C"]
    assert {p.records[0]["Season"] for p in got} == {"2024-25"}


@pytest.mark.parametrize(
    ("selected", "why"),
    [
        ((), "no Year \\(str\\) filter set to '2025' on Map"),
        ((("Year (str)", "2026", ("Map",)),), "has 2026 selected"),
        ((("Year (str)", "2025", ("Title",)),), "filter set to '2025' on Map"),
    ],
)
def test_a_filter_not_selected_or_not_applied_to_a_sheet_read_stops_the_read(
    selected: tuple[tuple[str, str, tuple[str, ...]], ...], why: str
) -> None:
    body = _map_answer(selected=selected)
    with pytest.raises(tb.TableauLayoutError, match=why):
        list(tb.pages(_filtered_entry(body, **FILTERED), lambda url: raw(url, body)))


def test_a_filter_the_dashboard_ignored_stops_the_read() -> None:
    # The filter list says 2025 while the data heading still says 2026.
    body = _map_answer(year="2026", selected=(("Year (str)", "2025", ("Map",)),))
    e = _filtered_entry(body, **FILTERED)
    with pytest.raises(tb.TableauLayoutError, match="asked for '2025' and its field .* shows 2026"):
        list(tb.pages(e, lambda url: raw(url, body)))


def test_marks_the_entry_reads_but_the_dashboard_no_longer_draws_stop_the_read() -> None:
    body = _map_answer()
    e = _filtered_entry(body, **{**FILTERED, "only_marks": {"Map": {"State (alias)": "Ohio"}}})
    with pytest.raises(tb.TableauLayoutError, match="no longer has the marks"):
        list(tb.pages(e, lambda url: raw(url, body)))


@pytest.mark.parametrize(("code", "status"), [("no_data", None), ("http_error", 404)])
def test_a_tab_that_sends_nothing_is_named(code: str, status: int | None) -> None:
    def gone(url: str) -> RawFetch:
        raise FetchRefused(code, "The dashboard sent no data.", status=status)

    e = _filtered_entry(_map_answer(), **FILTERED)
    with pytest.raises(FetchRefused, match="no data for the tab 'Outbreaks'.*renamed or removed") as seen:
        list(tb.pages(e, gone))
    assert seen.value.code == code


@pytest.mark.parametrize(("code", "status"), [("blocked", 403), ("http_error", 503)])
def test_another_failure_is_not_read_as_a_renamed_tab(code: str, status: int) -> None:
    def refused(url: str) -> RawFetch:
        raise FetchRefused(code, "The host refused this program.", status=status)

    with pytest.raises(FetchRefused, match="^The host refused"):
        list(tb.pages(_filtered_entry(_map_answer(), **FILTERED), refused))


@pytest.mark.parametrize(
    ("given_", "why"),
    [
        ({"filters": {"view": ["1"]}}, "can't be named view"),
        ({"filters": {"Year": ["1" * 101]}}, "never blank"),
        ({"filters": {"Year": [str(i) for i in range(25)]}}, "at most 3 filters and 24"),
        ({"filters": {"Year": []}, "shows": {"F": "Year"}}, "never blank"),
        ({"filters": {"Year": ["1", "1"]}, "shows": {"F": "Year"}}, "twice"),
        ({"filters": {"Year": ["1"]}, "shows": {"F": "Season"}}, "name of one of the view's filters"),
        ({"only_marks": {"Other": {"State": None}}}, "doesn't read"),
        ({"only_marks": {"Map": {}}}, "at least one field"),
    ],
)
def test_a_view_s_selection_is_checked_when_the_catalog_loads(given_: dict[str, Any], why: str) -> None:
    with pytest.raises(ValidationError, match=why):
        _view(**given_)
