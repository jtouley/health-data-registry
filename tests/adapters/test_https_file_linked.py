"""https_file's linked and cells settings: files found by link text, and report sheets read cell by cell."""

from __future__ import annotations

import io
import re
import zipfile
from typing import Any

import pytest

from health_data_registry.adapters import LayoutError, pages, publisher_fields
from health_data_registry.fetch import FetchRefused
from tests.adapters.helpers import HOST, Site, entry, xlsx_bytes, zip_bytes

PAGE = f"https://{HOST}/toy/data"
ALPHA = f"https://{HOST}/toy/files/a.xlsx?rev=1"
BETA = f"https://{HOST}/toy/files/b.xlsx?rev=2"


def _page(*links: tuple[str, str]) -> bytes:
    body = "".join(f'<a href="{href}">{text}</a>' for href, text in links)
    return f"<html><body>{body}<a href='/toy/other.pdf'>Questions</a></body></html>".encode()


INDEX = _page(("files/a.xlsx?rev=1", "Alpha County report"), ("files/b.xlsx?rev=2", "Beta County report"))


def _report(figure: str) -> bytes:
    """A made-up one-sheet report: a heading over two columns, a labelled figure, an empty cell shown as a dot."""
    return xlsx_bytes(
        [[("s", 0, 0)], [None], [("s", 1, 0), ("n", figure, 1), ("s", 2, 0)]],
        shared=["Population", "Total", "."],
        xf_formats=[0, 10],
        merged=["A1:C1"],
    )


def _entry(**block: Any) -> Any:
    linked = {"link_text_pattern": r"(.+) County report", "field": "county", "max_files": 5}
    return entry(
        "https_file", {"format": "xlsx", "sheet": "Table 1", "cells": True, "linked": linked, **block}
    )


def _read(site: Site, e: Any) -> list[Any]:
    return list(pages(e, site))


def test_each_linked_report_is_read_cell_by_cell_under_its_name() -> None:
    site = Site({PAGE: INDEX, ALPHA: _report("0.5"), BETA: _report("7")})
    got = _read(site, _entry())
    assert site.calls == [PAGE, ALPHA, BETA]
    assert got[0].records == []  # the page that links the files is kept, with no records
    alpha = got[1].records
    assert [(r["county"], r["sheet_row"], r["sheet_column"], r["value"]) for r in alpha] == [
        ("Alpha", "1", "A", "Population"),
        ("Alpha", "3", "A", "Total"),
        ("Alpha", "3", "B", "0.5"),
        ("Alpha", "3", "C", "."),
    ]
    assert alpha[0]["merged_range"] == "A1:C1" and alpha[1]["merged_range"] is None
    assert alpha[2]["number_format"] == "0.00%"
    assert alpha[0]["document_url"] == ALPHA and got[2].records[0]["county"] == "Beta"


def test_a_report_that_cannot_be_read_is_listed_and_the_others_load() -> None:
    got = _read(Site({PAGE: INDEX, ALPHA: b"<html>not a workbook</html>", BETA: _report("7")}), _entry())
    assert got[1].records == [] and got[1].rejected[0]["reason"].startswith("Alpha: ")
    assert {r["county"] for r in got[2].records} == {"Beta"}


def test_a_load_with_no_readable_report_is_refused() -> None:
    with pytest.raises(LayoutError, match="none of the 2 linked files"):
        _read(Site({PAGE: INDEX, ALPHA: b"x", BETA: b"y"}), _entry())


def test_a_refused_file_stops_the_run() -> None:
    refused = FetchRefused("blocked", "refused", status=403)
    site = Site({PAGE: INDEX, ALPHA: refused})
    with pytest.raises(FetchRefused):
        _read(site, _entry())
    assert site.calls == [PAGE, ALPHA]


@pytest.mark.parametrize(
    ("index", "match"),
    [
        (_page(("files/a.xlsx", "Annual summary")), "links no file"),
        (
            _page(("files/a.xlsx", "A County report"), ("files/b.xlsx", "A County report")),
            "two different files",
        ),
        (_page(("files/a.xlsx", "A County report"), ("files/a.xlsx", "B County report")), "under two names"),
        (_page(("https://elsewhere.example/a.xlsx", "A County report")), "links no file"),
        (_page(*((f"files/{n}.xlsx", f"{n} County report") for n in "abcdef")), "more than 5"),
    ],
)
def test_a_changed_page_is_refused_before_any_file_is_asked_for(index: bytes, match: str) -> None:
    site = Site({PAGE: index})
    with pytest.raises(LayoutError, match=match):
        _read(site, _entry())
    assert site.calls == [PAGE]


def test_a_table_file_found_by_link_text_whose_columns_differ_is_listed() -> None:
    def table(label: str) -> bytes:
        return xlsx_bytes([[("s", 0, 0)], [("n", "1", 0)]], shared=[label])

    e = _entry(cells=False)
    got = _read(Site({PAGE: INDEX, ALPHA: table("Cases"), BETA: table("Deaths")}), e)
    assert got[1].records[0]["Cases"] == "1" and got[1].records[0]["county"] == "Alpha"
    assert "columns differ" in got[2].rejected[0]["reason"]


def test_the_drift_check_names_the_fields_a_cell_record_has() -> None:
    fields = publisher_fields(_entry(), Site({PAGE: INDEX, ALPHA: _report("1")}))
    assert {"county", "sheet_row", "value", "merged_range", "document_url"} <= fields


def _only_visible(workbook: bytes) -> bytes:
    """The made-up workbook with its second sheet taken out of the workbook's list."""
    with zipfile.ZipFile(io.BytesIO(workbook)) as zf:
        members = {name: zf.read(name) for name in zf.namelist()}
    members["xl/workbook.xml"] = re.sub(rb'<sheet name="Notes"[^>]*/>', b"", members["xl/workbook.xml"])
    return zip_bytes(members)


def test_without_a_sheet_name_the_only_visible_sheet_is_read() -> None:
    e = _entry(sheet=None)
    got = _read(Site({PAGE: INDEX, ALPHA: _only_visible(_report("1")), BETA: _report("2")}), e)
    assert {r["sheet_name"] for r in got[1].records} == {"Table 1"}
    assert "2 visible sheets" in got[2].rejected[0]["reason"]


@pytest.mark.parametrize(
    "block",
    [
        {"format": "csv", "cells": True},
        {"format": "xlsx", "cells": True, "header_row": 3},
        {"format": "xlsx", "cells": True, "linked": {"link_text_pattern": "(.+)", "field": "value"}},
        {
            "format": "xlsx",
            "linked": {"link_text_pattern": "(.+)", "field": "county"},
        },  # a table names its sheet
        {"format": "csv", "linked": {"link_text_pattern": "no group", "field": "county"}},
    ],
)
def test_settings_that_do_not_fit_are_refused_at_load(block: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        entry("https_file", block)
