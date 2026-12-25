"""https_file: csv, xlsx and zip members, table-driven over tiny hand-written files (no publisher's file)."""

from __future__ import annotations

import hashlib
import io
import json
import stat
import zipfile
from dataclasses import dataclass, field
from typing import Any

import pytest

from health_data_registry.adapters import DOCUMENT_FIELDS, LayoutError, archive, pages, publisher_fields
from health_data_registry.adapters.archive import ArchiveRefused, Caps, SafeZip, read_member, read_members
from health_data_registry.adapters.row_guard import RowLevelRefused
from health_data_registry.adapters.xlsx import XlsxRefused
from tests.adapters.helpers import (
    HOST,
    Site,
    entry,
    flags_on_load_refuses_live,
    published,
    xlsx_bytes,
    zip_bytes,
)

URL = f"https://{HOST}/toy/data"
CSV = b'County,Year,Cases\nWayne,2024,"1,204"\nOakland,2024,*\n'
# A workbook: header in row 1, a percent stored as 0.123, a date stored as its serial, a formula's cached value.
WB = xlsx_bytes(
    [
        [("s", 0, 0), ("s", 1, 0), ("s", 2, 0), ("s", 3, 0)],
        [("s", 4, 0), ("n", "0.123", 1), ("n", "45292", 2), ("f", ("B2*100", "12.3"), 0)],
    ],
    shared=["County", "Share", "Week", "Percent", "Wayne"],
    custom_formats={164: "0.0%"},
    xf_formats=[0, 164, 14],
)


@dataclass
class Case:
    name: str
    block: dict[str, Any]
    content: bytes
    records: list[dict[str, Any]] | None = None
    refused: type[Exception] | None = None
    match: str | None = None
    source: dict[str, Any] = field(default_factory=dict)
    max_rows: int | None = None


def _bomb() -> bytes:
    return zip_bytes({"data.csv": b"a,b\n" + b"0" * 2_000_000})


CASES = [
    Case(
        "csv as printed",
        {"format": "csv"},
        CSV,
        [
            {"County": "Wayne", "Year": "2024", "Cases": "1,204"},
            {"County": "Oakland", "Year": "2024", "Cases": "*"},
        ],
    ),
    Case(
        "csv latin-1",
        {"format": "csv", "encoding": "latin-1"},
        "Place,N\nDoña Ana,3\n".encode("latin-1"),
        [{"Place": "Doña Ana", "N": "3"}],
    ),
    Case(
        "csv pipe delimiter",
        {"format": "csv", "delimiter": "|"},
        b"STATE|STATEFP|STATE_NAME\nMI|26|Michigan\n",
        [{"STATE": "MI", "STATEFP": "26", "STATE_NAME": "Michigan"}],
    ),
    Case(
        "csv pipe delimiter keeps a comma in a field",
        {"format": "csv", "delimiter": "|"},
        b"STATE|STATE_NAME\nDC|Washington, District of Columbia\n",
        [{"STATE": "DC", "STATE_NAME": "Washington, District of Columbia"}],
    ),
    Case(
        "header row 3, footer skipped",
        {"format": "csv", "header_row": 3, "skip_footer_rows": 1},
        b"Title\n\nCounty,Cases\nWayne,4\nSource: the county\n",
        [{"County": "Wayne", "Cases": "4"}],
    ),
    Case(
        "max_rows",
        {"format": "csv"},
        CSV,
        [{"County": "Wayne", "Year": "2024", "Cases": "1,204"}],
        max_rows=1,
    ),
    Case(
        "ragged csv refused",
        {"format": "csv"},
        b"A,B\n1\n",
        refused=LayoutError,
        match="one value per column",
    ),
    Case("repeated label refused", {"format": "csv"}, b"A,A\n1,2\n", refused=LayoutError, match="repeats"),
    Case(
        "empty label refused", {"format": "csv"}, b"A,,B\n1,2,3\n", refused=LayoutError, match="empty label"
    ),
    Case("not that encoding", {"format": "csv"}, b"A\n\xff\n", refused=LayoutError, match="utf-8"),
    Case(
        "over max_rows refused",
        {"format": "csv", "max_rows": 1},
        CSV,
        refused=LayoutError,
        match="more than 1",
    ),
    Case("no header row", {"format": "csv", "header_row": 9}, CSV, refused=LayoutError, match="no row 9"),
    Case(
        "xlsx stored values and formats",
        {"format": "xlsx", "sheet": "Table 1"},
        WB,
        [
            {
                "County": "Wayne",
                "Share": "0.123",
                "Week": "45292",
                "Percent": "12.3",
                "County (number format)": "General",
                "Share (number format)": "0.0%",
                "Week (number format)": "mm-dd-yy",
                "Percent (number format)": "General",
            }
        ],
    ),
    Case(
        "zip member csv",
        {"format": "csv", "zip_member": "data/cases.csv"},
        zip_bytes({"data/cases.csv": b"A,B\n1,2\n", "readme.txt": b"x"}),
        [{"A": "1", "B": "2"}],
    ),
    Case(
        "zip member xlsx",
        {"format": "xlsx", "sheet": "Table 1", "zip_member": "book.xlsx"},
        zip_bytes({"book.xlsx": WB}),
        None,
    ),
    Case(
        "zip member missing",
        {"format": "csv", "zip_member": "nope.csv"},
        zip_bytes({"a.csv": b"A\n1\n"}),
        refused=ArchiveRefused,
        match="no entry",
    ),
    Case(
        "nested zip refused",
        {"format": "csv", "zip_member": "inner.zip"},
        zip_bytes({"inner.zip": zip_bytes({"a.csv": b"A\n"})}),
        refused=ArchiveRefused,
        match="nested",
    ),
    Case(
        "zip bomb refused",
        {"format": "csv", "zip_member": "data.csv"},
        _bomb(),
        refused=ArchiveRefused,
        match="expands",
    ),
    Case(
        "not a zip",
        {"format": "csv", "zip_member": "a.csv"},
        b"hello",
        refused=ArchiveRefused,
        match="not a readable",
    ),
    Case(
        "hidden sheet refused",
        {"format": "xlsx", "sheet": "Table 1"},
        xlsx_bytes([[("inlineStr", "A", 0)]], state="hidden"),
        refused=XlsxRefused,
        match="hidden",
    ),
    Case(
        "missing sheet refused",
        {"format": "xlsx", "sheet": "Other"},
        WB,
        refused=XlsxRefused,
        match="no sheet",
    ),
    Case(
        "formula without a saved value",
        {"format": "xlsx", "sheet": "Table 1"},
        xlsx_bytes([[("inlineStr", "A", 0)], [("f", ("1+1", None), 0)]]),
        refused=XlsxRefused,
        match="no saved value",
    ),
    Case(
        "merged header refused",
        {"format": "xlsx", "sheet": "Table 1"},
        xlsx_bytes(
            [[("inlineStr", "A", 0), ("inlineStr", "B", 0)], [("n", "1", 0), ("n", "2", 0)]], merged=["A1:B1"]
        ),
        refused=LayoutError,
        match="merged",
    ),
    Case(
        "entity in xlsx refused",
        {"format": "xlsx", "sheet": "Table 1"},
        xlsx_bytes([[("inlineStr", "A", 0)]], prolog='<!DOCTYPE x [<!ENTITY e "boom">]>'),
        refused=XlsxRefused,
        match="not plain XML",
    ),
    Case("trailing empty column kept out", {"format": "csv"}, b"A,\n1,\n", [{"A": "1"}]),
    Case(
        "value past the last label",
        {"format": "csv"},
        b"A,\n1,2\n",
        refused=LayoutError,
        match="past the last",
    ),
    Case(
        "pinned file changed",
        {"format": "csv", "expected_sha256": "0" * 64},
        CSV,
        refused=LayoutError,
        match="changed",
    ),
    Case(
        "header_row_finder",
        {"format": "csv"},
        b"Report\nnote\nCounty,N\nWayne,1\n",
        [{"County": "Wayne", "N": "1"}],
        source={
            "extensions": [{"name": "header_row_finder", "hook": "locate", "args": {"first_cell": "County"}}]
        },
    ),
    Case(
        "row-level file refused by the core guard",
        {"format": "csv"},
        b"Patient Name,Age,Sex\nX,40,F\n",
        refused=RowLevelRefused,
    ),
]


@pytest.mark.parametrize("case", CASES, ids=[c.name for c in CASES])
def test_https_file(case: Case) -> None:
    e = entry("https_file", case.block, **case.source)
    site = Site({URL: case.content})
    if case.refused is RowLevelRefused:
        flags_on_load_refuses_live(e, site, max_rows=case.max_rows)
        return
    if case.refused is not None:
        with pytest.raises(case.refused, match=case.match):
            list(pages(e, site, max_rows=case.max_rows))
        return
    got = list(pages(e, site, max_rows=case.max_rows))
    assert len(got) == 1 and got[0].fetch.content == case.content  # the raw store keeps the file as sent
    if case.records is not None:
        assert published(got[0]) == case.records
    if "zip_member" in case.block:
        member = case.block["zip_member"]
        data = zipfile.ZipFile(io.BytesIO(case.content)).read(member)
        assert got[0].provenance == {"zip_member": member, "member_sha256": hashlib.sha256(data).hexdigest()}


def test_xlsx_in_zip_reads_the_same_as_alone() -> None:
    alone = list(pages(entry("https_file", {"format": "xlsx", "sheet": "Table 1"}), Site({URL: WB})))
    zipped = entry("https_file", {"format": "xlsx", "sheet": "Table 1", "zip_member": "book.xlsx"})
    inside = list(pages(zipped, Site({URL: zip_bytes({"book.xlsx": WB})})))
    assert published(alone[0]) == published(inside[0])


def test_every_column_is_handed_on_with_its_format() -> None:
    e = entry("https_file", {"format": "xlsx", "sheet": "Table 1"})
    got = published(list(pages(e, Site({URL: WB}), fields=["Share"]))[0])
    # hard rule 15: the raw layer keeps every column the file has, not only the contract's
    assert got[0]["Share"] == "0.123" and got[0]["Share (number format)"] == "0.0%" and len(got[0]) > 2


def test_publisher_fields() -> None:
    assert publisher_fields(entry("https_file", {"format": "csv"}), Site({URL: CSV})) == {
        "County",
        "Year",
        "Cases",
        *DOCUMENT_FIELDS,
    }
    xl = publisher_fields(entry("https_file", {"format": "xlsx", "sheet": "Table 1"}), Site({URL: WB}))
    assert "Share" in xl and "Share (number format)" in xl


def _raw_zip(infos: list[tuple[zipfile.ZipInfo, bytes]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for info, data in infos:
            zf.writestr(info, data)
    return buf.getvalue()


CAPS = Caps(max_uncompressed_bytes=10_000, max_ratio=50, max_members=3)


def _encrypted() -> bytes:
    raw = bytearray(_raw_zip([(zipfile.ZipInfo("a.csv"), b"A\n")]))
    # set the encryption bit in the local header and the central directory entry
    raw[6] |= 1
    cd = raw.rfind(b"PK\x01\x02")
    raw[cd + 8] |= 1
    return bytes(raw)


def _symlink() -> bytes:
    info = zipfile.ZipInfo("link.csv")
    info.external_attr = (stat.S_IFLNK | 0o777) << 16
    return _raw_zip([(info, b"/etc/passwd")])


def _dup() -> bytes:
    import warnings

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return _raw_zip([(zipfile.ZipInfo("a.csv"), b"1"), (zipfile.ZipInfo("./a.csv"), b"2")])


@pytest.mark.parametrize(
    ("content", "match"),
    [
        (_encrypted(), "encrypted"),
        (_symlink(), "symbolic link"),
        (_dup(), "two entries"),
        (_raw_zip([(zipfile.ZipInfo("../x.csv"), b"1")]), "outside"),
        (_raw_zip([(zipfile.ZipInfo("/x.csv"), b"1")]), "outside"),
        (zip_bytes({f"{i}.csv": b"1" for i in range(4)}), "entries"),
        (zip_bytes({"a.csv": b"1" * 20_000}, compression=zipfile.ZIP_STORED), "expands to"),
    ],
    ids=["encrypted", "symlink", "duplicate", "dotdot", "absolute", "too-many", "too-big"],
)
def test_archive_refusals(content: bytes, match: str) -> None:
    with pytest.raises(ArchiveRefused, match=match):
        SafeZip(content, CAPS)


def test_archive_reads_member_and_caps_what_it_inflates() -> None:
    assert read_member(zip_bytes({"a.csv": b"A\n1\n"}), "a.csv", CAPS) == b"A\n1\n"
    z = SafeZip(zip_bytes({"a.csv": b"x" * 9_000}), Caps(10_000, 10_000, 3))
    assert len(z.read("a.csv")) == 9_000
    tight = SafeZip(zip_bytes({"a.csv": b"x" * 9_000}), Caps(10_000, 10_000, 3))
    tight.caps = Caps(
        100, 10_000, 3
    )  # a header that lies about its size gains nothing: the read is capped too
    with pytest.raises(ArchiveRefused, match="past its cap"):
        tight.read("a.csv")


# ------------------------------------------------------------------------------- fix round of #148: refusals


def _patched(part: str, old: str, new: str, wb: bytes = WB) -> bytes:
    src = zipfile.ZipFile(io.BytesIO(wb))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as out:
        for name in src.namelist():
            data = src.read(name)
            if name == part:
                assert old.encode() in data
                data = data.replace(old.encode(), new.encode())
            out.writestr(name, data)
    return buf.getvalue()


SHEET = "xl/worksheets/sheet1.xml"


@pytest.mark.parametrize(
    ("content", "match"),
    [
        # two cells at the far corners: tiny on disk, two billion cells as a dense grid
        (_patched(SHEET, '<c r="D2" s="0">', '<c r="BXX999999"><v>1</v></c><c r="D2" s="0">'), "more cells"),
        (_patched(SHEET, '<c r="B2" s="1">', '<c r="B2" s="-1">'), "below zero"),
        (_patched(SHEET, '<c r="B2" s="1">', '<c r="B2" s="9">'), "style the workbook doesn't have"),
        (_patched(SHEET, '<c r="B2" s="1">', '<c r="B2" s="x">'), "not a whole number"),
        (_patched(SHEET, '<c r="C2" s="2">', '<c r="B2" s="2">'), "two cells at B2"),
        (_patched("xl/workbook.xml", 'name="Notes"', 'name="Table 1"'), "2 sheets named"),
    ],
)
def test_ambiguous_or_oversized_sheets_are_refused(content: bytes, match: str) -> None:
    e = entry("https_file", {"format": "xlsx", "sheet": "Table 1"})
    with pytest.raises(LayoutError, match=match):
        list(pages(e, Site({URL: content})))


def test_the_archive_cap_counts_every_part_read() -> None:
    from health_data_registry.adapters.archive import ArchiveRefused, Caps, SafeZip

    zf = SafeZip(zip_bytes({"a.txt": b"x" * 400, "b.txt": b"y" * 400}), Caps(1_000, 1_000, 5))
    zf.read("a.txt")
    zf.read("b.txt")
    with pytest.raises(ArchiveRefused, match="past its cap"):
        zf.read("a.txt")  # 1,200 bytes inflated in all: past the archive's cap of 1,000


def test_a_locate_extension_is_named_once_and_its_row_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    from pydantic import ValidationError as _VE

    from health_data_registry.adapters.extensions import EXTENSIONS, Extension, Location
    from health_data_registry.source_config import Strict

    monkeypatch.setitem(
        EXTENSIONS,
        "probe_locate",
        Extension("probe_locate", "locate", Strict, lambda a, g: Location(-1), "test"),
    )
    use = {"name": "header_row_finder", "hook": "locate", "args": {"first_cell": "County"}}
    with pytest.raises(_VE, match="one locate extension at most"):  # a second would be ignored
        entry("https_file", {"format": "csv"}, extensions=[use, {"name": "probe_locate", "hook": "locate"}])
    e = entry("https_file", {"format": "csv"}, extensions=[{"name": "probe_locate", "hook": "locate"}])
    with pytest.raises(LayoutError, match="named row -1"):
        list(pages(e, Site({URL: CSV})))


def test_a_header_the_extension_cannot_find_is_a_layout_refusal() -> None:
    e = entry("https_file", {"format": "csv"},
              extensions=[{"name": "header_row_finder", "hook": "locate", "args": {"first_cell": "Region"}}])  # fmt: skip
    with pytest.raises(LayoutError, match="no row in the first"):
        list(pages(e, Site({URL: CSV})))


def test_skipped_footer_rows_are_recorded() -> None:
    e = entry("https_file", {"format": "csv", "skip_footer_rows": 1})
    got = list(pages(e, Site({URL: CSV})))
    assert got[0].provenance["skipped_footer_rows"] == "1" and len(got[0].records) == 1


# ------------------------------------------------------------------ zip_members: several members, one header


def _members(**files: bytes) -> bytes:
    return zip_bytes({f"d/{k}.csv": v for k, v in files.items()})


def test_zip_members_are_read_in_order_as_one_table() -> None:
    content = _members(
        b=b"STI,Rate\nGonorrhea,12\n", a=b"STI,Rate\nChlamydia,1,038\n".replace(b"1,038", b'"1,038"')
    )
    block = {"format": "csv", "zip_members": ["d/b.csv", "d/a.csv"]}
    got = list(pages(entry("https_file", block), Site({URL: content})))
    assert published(got[0]) == [{"STI": "Gonorrhea", "Rate": "12"}, {"STI": "Chlamydia", "Rate": "1,038"}]
    zf = zipfile.ZipFile(io.BytesIO(content))
    assert got[0].provenance == {
        "zip_members": '["d/b.csv", "d/a.csv"]',
        "member_sha256s": json.dumps(
            {m: hashlib.sha256(zf.read(m)).hexdigest() for m in ["d/b.csv", "d/a.csv"]}
        ),
    }
    assert got[0].fetch.content == content  # the raw store keeps the archive as sent


@pytest.mark.parametrize(
    ("files", "block", "match"),
    [
        ({"a": b"STI,Rate\nx,1\n", "b": b"STI,Cases\ny,2\n"}, {}, "differs from the first"),
        ({"a": b"STI,Rate\nx,1\n", "b": b"Rate,STI\n2,y\n"}, {}, "differs from the first"),
        ({"a": b"STI,Rate\nx,1\n"}, {}, "no entry"),
        (
            {"a": b"A\n1\n", "b": b"A\n2\n"},
            {"max_rows": 1},
            "named in zip_members have more than 1 rows together",
        ),
    ],
    ids=["other label", "other order", "missing member", "rows of all members counted"],
)
def test_zip_members_refusals(files: dict[str, bytes], block: dict[str, Any], match: str) -> None:
    e = entry("https_file", {"format": "csv", "zip_members": ["d/a.csv", "d/b.csv"], **block})
    with pytest.raises((LayoutError, ArchiveRefused), match=match):
        list(pages(e, Site({URL: _members(**files)})))


def test_zip_members_declared_sizes_count_together() -> None:
    # each member's declared size alone is under the cap; together they are not, so the archive is refused before
    # any member is read (test_read_members_counts_every_member_against_one_cap pins the shared read cap)
    content = _members(a=b"A\n" + b"1\n" * 400, b=b"A\n" + b"2\n" * 400)
    e = entry(
        "https_file",
        {"format": "csv", "zip_members": ["d/a.csv", "d/b.csv"], "max_uncompressed_bytes": 1_000},
    )
    with pytest.raises(ArchiveRefused, match="expands to"):
        list(pages(e, Site({URL: content})))


def test_read_members_counts_every_member_against_one_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    from health_data_registry.adapters import archive

    opened: list[SafeZip] = []

    class Counting(SafeZip):
        def __init__(self, content: bytes, caps: Caps, **kw: Any) -> None:
            super().__init__(content, caps, **kw)
            opened.append(self)

    monkeypatch.setattr(archive, "SafeZip", Counting)
    content = zip_bytes({"a.csv": b"x" * 400, "b.csv": b"y" * 400})
    got = archive.read_members(content, ["a.csv", "b.csv"], Caps(1_000, 1_000, 5))
    assert got == [b"x" * 400, b"y" * 400]
    assert len(opened) == 1  # one archive, so its read cap counts both members


# ------------------------------------------------------------------------------------------------ format json

JSON_BLOCK: dict[str, Any] = {
    "format": "json",
    "json_records": {
        "arrays": ["Totals", "BySite"],
        "array_field": "summary_table",
        "document_fields": ["Year"],
    },
}
DOC = b'{"Year": 2024, "Totals": [{"Pathogen": "<i>X</i>", "Cases": 10, "Rate": 8.30, "Flag": null, "Ok": true}], "BySite": [{"Pathogen": "<i>X</i>", "Site": "CA", "Cases": 4}], "Other": [{"a": 1}]}'


def test_json_records_keep_each_number_as_the_document_writes_it() -> None:
    got = list(pages(entry("https_file", JSON_BLOCK), Site({URL: DOC})))
    assert len(got) == 1 and got[0].fetch.content == DOC
    assert published(got[0]) == [
        # 8.30 stays "8.30" (never re-read through a float); null stays empty; the arrays not named are not read
        {"Pathogen": "<i>X</i>", "Cases": "10", "Rate": "8.30", "Flag": None, "Ok": "true", "Year": "2024",
         "summary_table": "Totals"},
        {"Pathogen": "<i>X</i>", "Site": "CA", "Cases": "4", "Year": "2024", "summary_table": "BySite"},
    ]  # fmt: skip


def test_query_years_reads_one_document_per_year_and_checks_its_year() -> None:
    block = {
        **JSON_BLOCK,
        "query_years": {"param": "year", "first": 2023, "last": 2024, "echo_field": "Year"},
    }
    doc = '{{"Year": {y}, "Totals": [{{"Pathogen": "X", "Cases": 1}}], "BySite": [{{"Site": "CA"}}]}}'
    site = Site({f"{URL}?year={y}": doc.format(y=y).encode() for y in (2023, 2024)})
    got = list(pages(entry("https_file", block), site))
    assert site.calls == [f"{URL}?year=2023", f"{URL}?year=2024"]
    assert [r["Year"] for p in got for r in published(p)] == ["2023", "2023", "2024", "2024"]
    # each year is its own raw fetch, with its own provenance on its rows
    assert [p.fetch.url for p in got] == site.calls
    # a publisher that answers an unasked year with another year's document is refused
    wrong = Site(
        {f"{URL}?year=2023": doc.format(y=2024).encode(), f"{URL}?year=2024": doc.format(y=2024).encode()}
    )
    with pytest.raises(LayoutError, match="asked for 2023"):
        list(pages(entry("https_file", block), wrong))
    # max_rows stops before the next year is fetched
    one = Site({f"{URL}?year=2023": doc.format(y=2023).encode()})
    assert sum(len(p.records) for p in pages(entry("https_file", block), one, max_rows=1)) == 1
    assert one.calls == [f"{URL}?year=2023"]


@pytest.mark.parametrize(
    ("content", "match"),
    [
        (b"\xff\xfe", "UTF-8 JSON"),
        (b"[1, 2]", "not a JSON object"),
        (b'{"Year": 1, "Totals": [], "BySite": [], "x": NaN}', "UTF-8 JSON"),
        (b'{"Totals": [], "BySite": []}', "top-level value 'Year'"),
        (b'{"Year": [1], "Totals": [], "BySite": []}', "top-level value 'Year'"),
        (b'{"Year": 1, "Totals": [{"a": 1}]}', "no array 'BySite'"),
        (b'{"Year": 1, "Totals": [{"a": 1}], "BySite": []}', "array 'BySite' is empty"),
        (b'{"Year": 1, "Totals": [{"a": 1, "a": 2}], "BySite": [{"a": 1}]}', "'a' appears more than once"),
        (
            b'{"Year": 1, "Year": 2, "Totals": [{"a": 1}], "BySite": [{"a": 1}]}',
            "'Year' appears more than once",
        ),
        (
            b'{"Year": 1, "Totals": [{"a": 1}], "Totals": [{"a": 2}], "BySite": [{"a": 1}]}',
            "'Totals' appears",
        ),
        (b'{"Year": 1, "Totals": [{"": 1}], "BySite": [{"a": 1}]}', "empty or blank key"),
        (b'{"Year": 1, "Totals": [{" ": 1}], "BySite": [{"a": 1}]}', "empty or blank key"),
        (b'{"Year": 1, "Totals": {"a": 1}, "BySite": []}', "no array 'Totals'"),
        (b'{"Year": 1, "Totals": [1], "BySite": []}', "other than records"),
        (b'{"Year": 1, "Totals": [{"a": {"b": 1}}], "BySite": []}', "object or a list"),
        (b'{"Year": 1, "Totals": [{"summary_table": "x"}], "BySite": []}', "a name the adapter adds"),
        (b'{"Year": 1, "Totals": [{"Year": 2}], "BySite": []}', "a name the adapter adds"),
        (b'{"Year": 1, "Totals": [{"document_url": "x"}], "BySite": []}', "a name the adapter adds"),
        (b"[" * 100_000 + b"]" * 100_000, "UTF-8 JSON"),
    ],
)
def test_json_layout_refusals(content: bytes, match: str) -> None:
    with pytest.raises(LayoutError, match=match):
        list(pages(entry("https_file", JSON_BLOCK), Site({URL: content})))


def test_json_caps_bytes_and_records() -> None:
    big = entry("https_file", {**JSON_BLOCK, "max_document_bytes": 10})
    with pytest.raises(LayoutError, match="larger than"):
        list(pages(big, Site({URL: DOC})))
    few = entry("https_file", {**JSON_BLOCK, "max_rows": 1})
    with pytest.raises(LayoutError, match="more than 1 records"):
        list(pages(few, Site({URL: DOC})))


def test_json_row_level_records_are_refused_by_the_core_guard() -> None:
    doc = b'{"Year": 1, "Totals": [{"Patient Name": "X", "Age": 40, "Sex": "F"}], "BySite": [{"Site": "CA"}]}'
    assert any(p.person_level for p in pages(entry("https_file", JSON_BLOCK), Site({URL: doc})))
    with pytest.raises(RowLevelRefused):
        list(pages(entry("https_file", JSON_BLOCK), Site({URL: doc}), live=True))


def test_json_publisher_fields_read_the_newest_year() -> None:
    block = {
        **JSON_BLOCK,
        "query_years": {"param": "year", "first": 2023, "last": 2024, "echo_field": "Year"},
    }
    site = Site({f"{URL}?year=2024": DOC})
    fields = publisher_fields(entry("https_file", block), site)
    assert site.calls == [f"{URL}?year=2024"]
    assert fields == {
        "Pathogen",
        "Cases",
        "Rate",
        "Flag",
        "Ok",
        "Site",
        "Year",
        "summary_table",
        *DOCUMENT_FIELDS,
    }


@pytest.mark.parametrize(
    ("block", "match"),
    [
        ({"format": "json"}, "json_records"),
        ({"format": "csv", "json_records": JSON_BLOCK["json_records"]}, "json_records"),
        ({**JSON_BLOCK, "zip_member": "a.json"}, "csv and xlsx only"),
        ({**JSON_BLOCK, "header_row": 2}, "csv and xlsx only"),
        ({**JSON_BLOCK, "zip_members": ["a.json", "b.json"]}, "csv and xlsx only"),
        (
            {
                "format": "csv",
                "query_years": {"param": "y", "first": 2020, "last": 2021, "echo_field": "Year"},
            },
            "json document only",
        ),
        (
            {
                **JSON_BLOCK,
                "expected_sha256": "0" * 64,
                "query_years": {"param": "y", "first": 2020, "last": 2021, "echo_field": "Year"},
            },
            "one pin",
        ),
        (
            {**JSON_BLOCK, "query_years": {"param": "y", "first": 2020, "last": 2021, "echo_field": "Other"}},
            "echo_field",
        ),
        (
            {**JSON_BLOCK, "query_years": {"param": "y", "first": 2021, "last": 2020, "echo_field": "Year"}},
            "at most 60",
        ),
        ({"format": "json", "json_records": {"arrays": ["a b"], "array_field": "tab"}}, "plain top-level"),
        ({"format": "json", "json_records": {"arrays": [], "array_field": "tab"}}, "at least 1"),
        (
            {
                "format": "json",
                "json_records": {"arrays": ["A"], "array_field": "tab", "document_fields": ["A"]},
            },
            "not both",
        ),
        ({**JSON_BLOCK, "max_document_bytes": 0}, "greater than or equal"),
        (
            {**JSON_BLOCK, "request": {"method": "POST", "encoding": "json", "bodies": [{"a": "b"}]}},
            "applies to csv and xlsx",
        ),
        ({**JSON_BLOCK, "max_document_bytes": 50_000_001}, "less than or equal"),
        (
            {
                "format": "json",
                "json_records": {"arrays": ["A"], "array_field": "tab", "document_fields": ["tab"]},
            },
            "array_field",
        ),
    ],
)
def test_json_config_refusals(block: dict[str, Any], match: str) -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match=match):
        entry("https_file", block)


def test_json_max_rows_caps_every_year_together() -> None:
    """max_rows caps the whole load, as it caps one csv or xlsx file: never once per yearly document."""
    block = {
        **JSON_BLOCK,
        "max_rows": 3,
        "query_years": {"param": "year", "first": 2023, "last": 2024, "echo_field": "Year"},
    }
    doc = '{{"Year": {y}, "Totals": [{{"Cases": 1}}], "BySite": [{{"Cases": 2}}]}}'
    site = Site({f"{URL}?year={y}": doc.format(y=y).encode() for y in (2023, 2024)})
    with pytest.raises(LayoutError, match="more than 3 records together"):
        list(pages(entry("https_file", block), site))


def test_query_years_builds_each_url_with_its_own_query() -> None:
    from health_data_registry.adapters.https_file import json_documents

    block = {
        **JSON_BLOCK,
        "query_years": {"param": "year", "first": 2023, "last": 2024, "echo_field": "Year"},
    }
    e = entry("https_file", block)
    with_query = e.model_copy(
        update={"source": e.source.model_copy(update={"api_url": f"{URL}?format=json"})}
    )
    assert [u for u, _ in json_documents(with_query, with_query.source.config())] == [
        f"{URL}?format=json&year=2023",
        f"{URL}?format=json&year=2024",
    ]
    for bad in (f"{URL}#frag", f"{URL}?year=1999"):
        odd = e.model_copy(update={"source": e.source.model_copy(update={"api_url": bad})})
        with pytest.raises(LayoutError, match="would not be the one sent"):
            json_documents(odd, odd.source.config())


def test_json_publisher_fields_keep_the_pin() -> None:
    pinned = entry("https_file", {**JSON_BLOCK, "expected_sha256": "0" * 64})
    with pytest.raises(LayoutError, match="document changed"):
        publisher_fields(pinned, Site({URL: DOC}))


@pytest.mark.parametrize(
    ("block", "match"),
    [
        ({"zip_members": ["a.csv"]}, "at least 2"),
        ({"zip_members": ["a.csv", "a.csv"]}, "twice"),
        ({"zip_members": ["a.csv", "../b.csv"]}, "zip_members '../b.csv' must be a plain relative path"),
        ({"zip_members": ["a.csv", "b.csv"], "zip_member": "a.csv"}, "not both"),
    ],
)
def test_zip_members_config_refusals(block: dict[str, Any], match: str) -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match=match):
        entry("https_file", {"format": "csv", **block})


def _big_workbook(label: str) -> bytes:
    # A small file that inflates to about 20 kB: one long shared string.
    return xlsx_bytes([[("s", 0, 0)], [("s", 1, 0)]], sheet="Data", shared=["A", label * 20_000])


@pytest.mark.parametrize(
    "member_field", [{}, {"member_field": "data_file"}], ids=["one header", "member_field"]
)
def test_xlsx_zip_members_share_one_inflate_budget(member_field: dict[str, str]) -> None:
    # each workbook alone inflates under the cap, both together do not: the cap is one budget across every
    # workbook read, never the full cap again for each member, with or without a header per member
    content = zip_bytes({"d/a.xlsx": _big_workbook("x"), "d/b.xlsx": _big_workbook("y")})
    block = {
        "format": "xlsx", "sheet": "Data", "zip_members": ["d/a.xlsx", "d/b.xlsx"], "max_ratio": 1_000, **member_field,
    }  # fmt: skip
    one = entry(
        "https_file",
        {
            **block,
            "zip_members": None,
            "member_field": None,
            "zip_member": "d/a.xlsx",
            "max_uncompressed_bytes": 30_000,
        },
    )
    assert [r["A"] for r in published(list(pages(one, Site({URL: content})))[0])] == ["x" * 20_000]
    both = entry("https_file", {**block, "max_uncompressed_bytes": 30_000})
    with pytest.raises(ArchiveRefused, match="the workbook: .* expands past its cap"):
        list(pages(both, Site({URL: content})))
    roomy = entry("https_file", {**block, "max_uncompressed_bytes": 60_000})
    assert len(published(list(pages(roomy, Site({URL: content})))[0])) == 2


def test_an_unset_zip_members_leaves_the_method_digest_as_it_was() -> None:
    # The digests of these configs before zip_members existed (main at e02f0e0): a new optional setting left unset
    # never changes the snapshot identity of a source that doesn't use it.
    from health_data_registry.adapters import method_digest
    from health_data_registry.source_config import HttpsFileConfig

    assert "zip_members" not in HttpsFileConfig(format="csv").model_dump(mode="json")
    assert method_digest(entry("https_file", {"format": "csv"})) == (
        "fd43bbfe56e5fb441a218c0007aa5d44f009947dede36e522dc832f42ff467fb"
    )
    xlsx = {"format": "xlsx", "sheet": "Data", "zip_member": "d/a.xlsx"}
    assert method_digest(entry("https_file", xlsx)) == (
        "ad1845a8bcec91cd6e04f836bba160a809b6136cf2eb8489358547dfc656c16d"
    )
    assert method_digest(entry("https_file", {"format": "csv", "zip_members": ["a.csv", "b.csv"]})) != (
        "fd43bbfe56e5fb441a218c0007aa5d44f009947dede36e522dc832f42ff467fb"
    )


# A header printed over three rows, as CDC's HIV surveillance tables print it: a merged group label over a merged
# age label over 'No.' and 'Rate', and two rows printed alike ('Subtotal') that only their position tells apart.
HEADED = xlsx_bytes(
    [
        [("str", "Table 16. Toy title", 0)],
        [None, ("str", "Diagnosis, 2024", 0), None, None, None],
        [None, ("str", "Aged 13+", 0), None, ("str", "Total", 0), None],
        [("str", "Area", 0), ("str", "No.", 0), ("str", "Rate", 0), ("str", "No.", 0), ("str", "Rate", 0)],
        [("str", "Alabama", 0), ("n", "688", 0), ("n", "15.8", 0), ("n", "691", 0), ("n", "13.4", 0)],
        [("str", "Subtotal", 0), ("n", "700", 0), ("n", "15", 0), ("n", "703", 0), ("n", "13", 0)],
        [("str", "Subtotal", 0), ("n", "9", 0), ("n", "11", 0), ("n", "9", 0), ("n", "10", 0)],
    ],
    sheet="Table 16",
    merged=["A1:E1", "B2:E2", "B3:C3", "D3:E3"],
)
HEADED_BLOCK = {"format": "xlsx", "sheet": "Table 16", "header_row": 4, "header_rows_above": 2}


def test_a_header_over_several_rows_reads_one_label_per_column() -> None:
    got = list(pages(entry("https_file", HEADED_BLOCK), Site({URL: HEADED})))
    first = got[0].records[0]
    assert first["Area"] == "Alabama"
    assert first["Diagnosis, 2024 | Aged 13+ | No."] == "688"  # merged cells give their text to every column
    assert first["Diagnosis, 2024 | Total | Rate"] == "13.4"
    assert len(got[0].records) == 3


def test_the_header_row_alone_repeats_labels_and_is_refused() -> None:
    with pytest.raises(LayoutError, match="repeats a label"):
        list(pages(entry("https_file", {**HEADED_BLOCK, "header_rows_above": 0}), Site({URL: HEADED})))


def test_rows_above_the_first_row_are_refused() -> None:
    with pytest.raises(LayoutError, match="no 5 rows above its header row"):
        list(pages(entry("https_file", {**HEADED_BLOCK, "header_rows_above": 5}), Site({URL: HEADED})))


def test_row_field_keeps_rows_printed_alike_apart() -> None:
    got = list(pages(entry("https_file", {**HEADED_BLOCK, "row_field": "sheet_row"}), Site({URL: HEADED})))
    subtotals = [r["sheet_row"] for r in got[0].records if r["Area"] == "Subtotal"]
    assert subtotals == ["6", "7"]  # the sheet's own 1-based rows, metadata beside the values as sent


def test_row_field_never_shadows_a_column_of_the_file() -> None:
    with pytest.raises(LayoutError, match="already a column"):
        list(pages(entry("https_file", {**HEADED_BLOCK, "row_field": "area"}), Site({URL: HEADED})))


def test_a_header_separator_with_no_visible_character_is_refused() -> None:
    with pytest.raises(ValueError, match="visible character"):
        entry("https_file", {**HEADED_BLOCK, "header_separator": "   "})


def test_a_value_printed_above_the_header_is_carried_on_every_record() -> None:
    block = {
        **HEADED_BLOCK,
        "printed_fields": [{"field": "table_no", "row": 1, "pattern": r"Table ([0-9]+)\. Toy title"}],
    }
    got = list(pages(entry("https_file", block), Site({URL: HEADED})))
    assert {r["table_no"] for r in got[0].records} == {"16"}


def test_a_printed_value_that_does_not_match_is_refused_never_guessed() -> None:
    block = {
        **HEADED_BLOCK,
        "printed_fields": [{"field": "table_no", "row": 1, "pattern": r"Table ([0-9]+)\. Other"}],
    }
    with pytest.raises(LayoutError, match="does not read as its catalogued pattern"):
        list(pages(entry("https_file", block), Site({URL: HEADED})))


def test_a_printed_row_must_sit_above_the_header() -> None:
    block = {**HEADED_BLOCK, "printed_fields": [{"field": "area_no", "row": 5, "pattern": r"(Alabama)"}]}
    with pytest.raises(LayoutError, match="not above the header row"):
        list(pages(entry("https_file", block), Site({URL: HEADED})))


def test_a_printed_pattern_has_exactly_one_group() -> None:
    with pytest.raises(ValueError, match="exactly 1 group"):
        entry(
            "https_file",
            {**HEADED_BLOCK, "printed_fields": [{"field": "t", "row": 1, "pattern": "Table 16"}]},
        )


def _headed(rows: list[list[Any]], merged: list[str]) -> bytes:
    return xlsx_bytes(rows, sheet="Table 16", merged=merged)


_BODY = [("str", "Alabama", 0), ("n", "688", 0), ("n", "15.8", 0)]


def test_a_column_with_no_header_row_cell_is_refused_not_named_by_the_rows_above() -> None:
    blank_under_group = _headed(
        [
            [("str", "Title", 0)],
            [None, ("str", "Diagnosis, 2024", 0), None],
            [None, ("str", "Aged 13+", 0), None],
            [("str", "Area", 0), None, ("str", "Rate", 0)],
            _BODY,
        ],
        ["B2:C2", "B3:C3"],
    )
    with pytest.raises(LayoutError, match="empty label"):
        list(pages(entry("https_file", HEADED_BLOCK), Site({URL: blank_under_group})))


def test_a_merged_cell_gives_its_text_once_and_never_from_above_the_named_rows() -> None:
    content = _headed(
        [
            [("str", "Table 16. Toy title", 0)],
            [("str", "Area of residence", 0), ("str", "Diagnosis, 2024", 0), None],
            [None, ("str", "Aged 13+", 0), None],
            [("str", "Code", 0), ("str", "No.", 0), ("str", "Rate", 0)],
            _BODY,
        ],
        ["A1:C1", "A2:A3", "B2:C2", "B3:C3"],  # a title over row 1, a label over rows 2 and 3
    )
    got = list(pages(entry("https_file", HEADED_BLOCK), Site({URL: content})))
    labels = [k for k in got[0].records[0] if not k.endswith(" (number format)")][:3]
    d = "Diagnosis, 2024 | Aged 13+"
    assert labels == ["Area of residence | Code", f"{d} | No.", f"{d} | Rate"]  # never 'Area ... | Area ...'
    block = {**HEADED_BLOCK, "header_rows_above": 1}
    one_row_above = list(pages(entry("https_file", block), Site({URL: content})))
    assert "Code" in one_row_above[0].records[0]  # A2:A3 starts above row 3, so it names nothing there


def test_two_merged_ranges_over_one_cell_are_refused() -> None:
    content = _headed(
        [
            [("str", "Title", 0)],
            [None, ("str", "Diagnosis, 2024", 0), None],
            [None, ("str", "Aged 13+", 0), None],
            [("str", "Area", 0), ("str", "No.", 0), ("str", "Rate", 0)],
            _BODY,
        ],
        ["B2:C2", "C2:C3"],
    )
    with pytest.raises(XlsxRefused, match="two merged ranges"):
        list(pages(entry("https_file", HEADED_BLOCK), Site({URL: content})))


def test_an_added_field_never_shadows_a_column_whatever_its_case() -> None:
    content = _headed(
        [
            [("str", "Title", 0)],
            [None, ("str", "Diagnosis, 2024", 0), None],
            [None, ("str", "Aged 13+", 0), None],
            [("str", "Sheet_Row", 0), ("str", "No.", 0), ("str", "Rate", 0)],
            _BODY,
        ],
        ["B2:C2", "B3:C3"],
    )
    with pytest.raises(LayoutError, match="already a column"):
        list(pages(entry("https_file", {**HEADED_BLOCK, "row_field": "sheet_row"}), Site({URL: content})))


@pytest.mark.parametrize(
    ("block", "match"),
    [
        ({"row_field": "year", "printed_fields": [{"field": "year", "row": 1, "pattern": "(T)"}]}, "twice"),
        ({"printed_fields": [{"field": "t", "row": 1, "pattern": "(T)"}] * 2}, "twice"),
        ({"row_field": "document_url"}, "adapter itself adds"),
        ({"printed_fields": [{"field": "failed_checks", "row": 1, "pattern": "(T)"}]}, "adapter itself adds"),
        ({"header_separator": "\x00|"}, "header_separator"),
        ({"header_separator": " |\n"}, "header_separator"),
    ],
)
def test_added_fields_and_the_separator_are_checked_when_the_catalog_loads(
    block: dict[str, Any], match: str
) -> None:
    with pytest.raises(ValueError, match=match):
        entry("https_file", {**HEADED_BLOCK, **block})


# zip_members: several members of one zip, each with its own header, read as one table.
MEMBERS = {"cases.csv": b"STI,Year,Cases\nChlamydia,2023,10\nnote\n", "rates.csv": b"STI,Year,Sex,Rate\nChlamydia,2023,Women,5.5\nnote\n"}  # fmt: skip
MEMBERS_BLOCK = {"format": "csv", "zip_members": ["cases.csv", "rates.csv"], "member_field": "data_file", "skip_footer_rows": 1}  # fmt: skip


def test_zip_members_are_one_table_each_row_naming_its_member() -> None:
    content = zip_bytes({**MEMBERS, "other.csv": b"X\n1\n"})
    got = list(pages(entry("https_file", MEMBERS_BLOCK), Site({URL: content})))
    assert len(got) == 1 and got[0].fetch.content == content  # one fetch: the zip as sent
    # Each member's own columns, as written; a column one member lacks is absent from its rows, never filled.
    assert published(got[0]) == [
        {"STI": "Chlamydia", "Year": "2023", "Cases": "10", "data_file": "cases.csv"},
        {"STI": "Chlamydia", "Year": "2023", "Sex": "Women", "Rate": "5.5", "data_file": "rates.csv"},
    ]
    sha = {m: hashlib.sha256(b).hexdigest() for m, b in MEMBERS.items()}
    assert got[0].provenance == {
        "zip_member_1": "cases.csv", "member_sha256_1": sha["cases.csv"], "skipped_footer_rows_1": "1",
        "zip_member_2": "rates.csv", "member_sha256_2": sha["rates.csv"], "skipped_footer_rows_2": "1",
    }  # fmt: skip
    fields = publisher_fields(entry("https_file", MEMBERS_BLOCK), Site({URL: content}))
    assert fields == {"STI", "Year", "Cases", "Sex", "Rate", "data_file", *DOCUMENT_FIELDS}


@pytest.mark.parametrize(
    ("members", "block", "refused", "match"),
    [
        ({"cases.csv": MEMBERS["cases.csv"]}, {}, ArchiveRefused, "no entry"),  # a declared member is missing
        ({**MEMBERS, "rates.csv": b"STI,Year,data_file\nx,1,y\nnote\n"}, {}, LayoutError, "already a column"),
        ({**MEMBERS, "rates.csv": b"sti,Year\nx,1\nnote\n"}, {}, LayoutError, "unlike an earlier member"),
        ({**MEMBERS, "rates.csv": b"A,\n1,2\nnote\n"}, {}, LayoutError, r"\(rates\.csv\): "),
        (MEMBERS, {"max_rows": 1}, LayoutError, "more than 1 rows together"),
    ],
)
def test_zip_members_with_member_field_refusals(
    members: dict[str, bytes], block: dict[str, Any], refused: type[Exception], match: str
) -> None:
    with pytest.raises(refused, match=match):
        list(pages(entry("https_file", {**MEMBERS_BLOCK, **block}), Site({URL: zip_bytes(members)})))


def test_zip_members_share_one_inflation_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    """One archive is opened for every member, so its cap on what is inflated counts the members together: two
    members that each fit under the cap alone are refused when, together, they pass it. (A header that lies about
    its sizes is simulated, as above, by tightening the caps after the archive's own checks.)"""
    opened: list[SafeZip] = []

    class Lying(SafeZip):
        def __init__(self, content: bytes, caps: Caps, **kw: Any) -> None:
            super().__init__(content, caps, **kw)
            self.caps = Caps(10_000, caps.max_ratio, caps.max_members)
            opened.append(self)

    monkeypatch.setattr(archive, "SafeZip", Lying)
    content = zip_bytes({"a.csv": b"x" * 6_000, "b.csv": b"y" * 6_000})
    got = read_members(content, ["a.csv"], Caps(100_000, 10_000, 3))
    assert [len(b) for b in got] == [6_000]
    with pytest.raises(ArchiveRefused, match="'b.csv' expands past its cap"):
        list(read_members(content, ["a.csv", "b.csv"], Caps(100_000, 10_000, 3)))
    assert len(opened) == 2  # one archive per call, never one per member


def test_zip_members_read_each_member_with_the_rows_left() -> None:
    """max_rows caps the members together, and each member is read with what the earlier ones left: rows up to the
    cap load, and a member that would pass it is refused before its rows are kept."""
    two = {
        **MEMBERS,
        "rates.csv": b"STI,Year,Sex,Rate\nChlamydia,2023,Women,5.5\nChlamydia,2023,Men,4.5\nnote\n",
    }
    ok = list(pages(entry("https_file", {**MEMBERS_BLOCK, "max_rows": 3}), Site({URL: zip_bytes(two)})))
    assert len(published(ok[0])) == 3
    with pytest.raises(LayoutError, match="more than 2 rows together"):
        list(pages(entry("https_file", {**MEMBERS_BLOCK, "max_rows": 2}), Site({URL: zip_bytes(two)})))


@pytest.mark.parametrize(
    ("block", "match"),
    [
        ({"zip_members": ["a.csv"], "member_field": "f"}, "at least 2"),
        ({"zip_members": ["a.csv", "b.csv"], "member_field": "f", "zip_member": "a.csv"}, "not both"),
        ({"member_field": "f"}, "needs zip_members"),
        ({"zip_members": ["a.csv", "a.csv"], "member_field": "f"}, "twice"),
        ({"zip_members": ["a.csv", "../a.csv"], "member_field": "f"}, "plain relative path"),
        ({"zip_members": ["a.csv", "b.csv"], "member_field": "document_url"}, "adapter itself adds"),
        ({"zip_members": ["a.csv", "b.csv"], "member_field": "f", "row_field": "f"}, "twice"),
        (
            {
                "zip_members": ["a.csv", "b.csv"],
                "member_field": "f",
                "request": {"method": "POST", "encoding": "form", "bodies": [{"a": "b"}]},
            },
            "declared POST",
        ),  # fmt: skip
    ],
)
def test_member_field_config_refusals(block: dict[str, Any], match: str) -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match=match):
        entry("https_file", {"format": "csv", **block})
    with pytest.raises(ValidationError, match="csv and xlsx only"):
        entry("https_file", {**JSON_BLOCK, "zip_members": ["a.json", "b.json"], "member_field": "f"})


def test_member_field_is_optional_with_zip_members() -> None:
    """Without member_field, zip_members reads members that share one header (and a declared POST is not refused);
    member_field opts in to a header per member."""
    shared = entry("https_file", {"format": "csv", "zip_members": ["a.csv", "b.csv"]}).source.config()
    assert shared.member_field is None and "member_field" not in shared.model_dump()
    post = {"method": "POST", "encoding": "form", "bodies": [{"a": "b"}]}
    assert entry("https_file", {"format": "csv", "zip_members": ["a.csv", "b.csv"], "request": post})


def test_delimiter_applies_to_csv_only() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="delimiter applies to csv only"):
        entry("https_file", {"format": "xlsx", "sheet": "Sheet1", "delimiter": "|"})
    with pytest.raises(ValidationError, match="delimiter"):
        entry("https_file", {"format": "csv", "delimiter": "::"})


def test_a_one_file_sources_config_is_dumped_as_before() -> None:
    """zip_members and member_field are left out of the dump when unused, so no other source's method digest (and
    snapshot id) changes; a source that uses them dumps them."""
    one = entry("https_file", {"format": "csv"}).source.config().model_dump()
    assert "zip_members" not in one and "member_field" not in one and "delimiter" not in one
    piped = entry("https_file", {"format": "csv", "delimiter": "|"}).source.config().model_dump()
    assert piped["delimiter"] == "|"
    many = entry("https_file", MEMBERS_BLOCK).source.config().model_dump()
    assert many["zip_members"] == ["cases.csv", "rates.csv"] and many["member_field"] == "data_file"


def _with_unread_sheet(size: int) -> bytes:
    """WB with one more sheet part that no read opens, ``size`` bytes uncompressed."""
    buf = io.BytesIO(WB)
    with zipfile.ZipFile(buf, "a", zipfile.ZIP_STORED) as z:
        z.writestr("xl/worksheets/sheet9.xml", b" " * size)
    return buf.getvalue()


def test_a_workbooks_size_cap_counts_only_the_parts_read() -> None:
    """#600: an unread sheet over the cap used to refuse the whole workbook."""
    block = {"format": "xlsx", "sheet": "Table 1", "max_uncompressed_bytes": 20_000}
    e = entry("https_file", block)
    assert published(list(pages(e, Site({URL: _with_unread_sheet(100_000)})))[0])
    tight = entry("https_file", {**block, "max_uncompressed_bytes": 300})
    with pytest.raises(ArchiveRefused, match="expands past its cap"):
        list(pages(tight, Site({URL: _with_unread_sheet(100_000)})))
    with pytest.raises(ArchiveRefused, match="expands to"):  # a plain archive still counts every entry
        SafeZip(_with_unread_sheet(100_000), Caps(20_000, 1_000, 50))


@pytest.mark.parametrize(
    ("block", "content", "shrunk"),
    [
        ({"format": "csv"}, b"A,B\n1,2\n3,4\n\nNote.\n", b"A,B\n1,2\n3,4\nNote.\n"),
        (
            {"format": "xlsx", "sheet": "Table 1"},
            xlsx_bytes([[("str", "A", 0)], [("n", "1", 0)], [("n", "3", 0)], [None], [("str", "Note.", 0)]]),
            xlsx_bytes([[("str", "A", 0)], [("n", "1", 0)], [("n", "3", 0)], [("str", "Note.", 0)]]),
        ),
    ],
    ids=["csv", "xlsx"],
)
def test_the_first_footer_row_is_checked(block: dict[str, Any], content: bytes, shrunk: bytes) -> None:
    """#599: a footer one row shorter used to cut the last data row without a word."""
    e = entry("https_file", {**block, "skip_footer_rows": 2, "footer_first_row": ""})
    assert [r["A"] for r in published(list(pages(e, Site({URL: content})))[0])] == ["1", "3"]
    with pytest.raises(LayoutError, match="the first of the 2 footer rows left out, reads '3'"):
        list(pages(e, Site({URL: shrunk})))


def test_the_footer_pattern_matches_the_whole_first_cell_of_every_zip_member() -> None:
    block = {"format": "csv", "zip_members": ["d/a.csv", "d/b.csv"], "skip_footer_rows": 1}
    e = entry("https_file", {**block, "footer_first_row": "Note:.*"})
    good = b"A\n1\n,Note: provisional\n"
    ok = good.replace(b"A\n1\n,", b"A,B\n1,2\n,")
    assert len(published(list(pages(e, Site({URL: _members(a=ok, b=ok)})))[0])) == 2
    with pytest.raises(LayoutError, match=r"d/b\.csv.*reads 'A Note: provisional'"):
        list(pages(e, Site({URL: _members(a=ok, b=b"A,B\n1,2\nA Note: provisional,\n")})))
    with pytest.raises(LayoutError, match="too short to hold"):
        list(pages(e, Site({URL: _members(a=ok, b=b"A,B\n")})))


def test_a_footer_pattern_needs_footer_rows() -> None:
    with pytest.raises(ValueError, match="needs skip_footer_rows"):
        entry("https_file", {"format": "csv", "footer_first_row": ""}).source.config()


def test_a_csv_value_past_the_size_limit_is_a_layout_refusal() -> None:
    e = entry("https_file", {"format": "csv"})
    with pytest.raises(LayoutError, match="line 2 can't be read as csv"):
        list(pages(e, Site({URL: b'A\n"' + b"x" * 200_000})))


@pytest.mark.parametrize(
    ("block", "content", "with_text"),
    [
        ({"format": "csv"}, b"A,B,\n1,2, \n", b"A,B,\n1,2, x\n"),
        (
            {"format": "xlsx", "sheet": "Table 1"},
            xlsx_bytes(
                [[("str", "A", 0), ("str", "B", 0)], [("n", "1", 0), ("n", "2", 0), ("str", " \n", 0)]]
            ),
            xlsx_bytes([[("str", "A", 0), ("str", "B", 0)], [("n", "1", 0), ("n", "2", 0), ("n", "0", 0)]]),
        ),
    ],
    ids=["csv", "xlsx"],
)
def test_white_space_past_the_last_labelled_column_is_blank(
    block: dict[str, Any], content: bytes, with_text: bytes
) -> None:
    """One cell holding only a space used to refuse the whole sheet; a real value there still does."""
    e = entry("https_file", block)
    (got,) = published(list(pages(e, Site({URL: content})))[0])
    assert (got["A"], got["B"]) == ("1", "2")
    with pytest.raises(LayoutError, match="has a value past the last labelled column"):
        list(pages(e, Site({URL: with_text})))


@pytest.mark.parametrize(
    ("block", "content"),
    [
        ({"format": "csv", "header_row": 2}, b'"Year \n 1",\r\n"95%  \r\n CI",B  C\n"1\n2",3\n'),
        (
            {"format": "xlsx", "sheet": "Table 1", "header_row": 2},
            xlsx_bytes(
                [
                    [("str", "Year \n 1", 0)],
                    [("str", "95%  \r\n CI", 0), ("str", "B  C", 0)],
                    [("str", "1\n2", 0), ("n", "3", 0)],
                ]
            ),
        ),
    ],
    ids=["csv", "xlsx"],
)
def test_a_header_line_break_joins_to_one_space_only_when_asked(
    block: dict[str, Any], content: bytes
) -> None:
    def read(**more: Any) -> dict[str, Any]:
        e = entry("https_file", {**block, "header_rows_above": 1, **more})
        (got,) = published(list(pages(e, Site({URL: content})))[0])
        fields = publisher_fields(e, Site({URL: content}))
        assert set(got) <= fields
        return got

    joined = read(join_header_line_breaks=True)
    labels = [k for k in joined if not k.endswith("(number format)")]
    assert labels == ["Year 1 | 95% CI", "B  C"]  # only a run with a line break is changed
    assert joined["Year 1 | 95% CI"].replace("\r", "") == "1\n2"  # a cell's value is as sent
    as_sent = [k.replace("\r\n", "\n") for k in read()]  # XML reads \r\n as \n
    assert as_sent[:2] == ["Year \n 1 | 95%  \n CI", "B  C"]


def test_two_labels_that_join_to_the_same_text_are_refused() -> None:
    e = entry("https_file", {"format": "csv", "join_header_line_breaks": True})
    with pytest.raises(LayoutError, match="repeats a label"):
        list(pages(e, Site({URL: b'"A\nB",A B\n1,2\n'})))
