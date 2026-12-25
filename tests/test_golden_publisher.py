"""eval/golden_publisher.py: the golden questions' own reading of a publisher's file. Every file here is made up."""

from __future__ import annotations

import io
import json
import zipfile
from collections.abc import Mapping
from decimal import Decimal
from typing import Any
from xml.sax.saxutils import escape

import pytest

from eval import golden_publisher as gp
from health_data_registry.fetch import FetchRefused
from health_data_registry.registry import Registry, load_registry

URL = "https://data.cdc.gov/resource/toy0-toy0.json"
CENSUS = "https://www2.census.gov/toy.csv"


@pytest.fixture(scope="module")
def catalogued() -> Registry:
    return load_registry()


def cell(**change: Any) -> dict[str, Any]:
    base = {"url": URL, "format": "json", "match": {"state": "WI"}, "column": "total"}
    return base | change


def population(**change: Any) -> dict[str, Any]:
    made = cell(url=CENSUS, format="csv", column="POP", source_id="census_county_pop")
    return made | change


def rate(**change: Any) -> dict[str, Any]:
    return {"rate": {"count": cell(), "population": population(), "per": 100000} | change}


def check(spec: Any, catalogued: Registry) -> bool:
    return gp.validate(spec, catalogued.get("cdc_lyme_county"), catalogued)


def test_a_cell_is_plain_and_a_rate_or_ratio_is_computed(catalogued: Registry) -> None:
    assert check(cell(), catalogued) is False
    assert check(rate(), catalogued) is True
    assert check({"ratio": [cell(), rate()]}, catalogued) is True


@pytest.mark.parametrize(
    ("bad", "why"),
    [
        ([], "a cell must be an object"),
        (cell(extra=1), "unknown key extra"),
        ({k: v for k, v in cell().items() if k != "column"}, "missing key column"),
        (cell(format="pdf"), "format must be one of"),
        (cell(header_row=2), "header_row does not apply to json"),
        (cell(format="csv", sheet="x"), "sheet does not apply to csv"),
        (cell(format="csv", header_row=0), "1 or more, for csv"),
        (cell(format="xlsx", header_row="2"), "0 or more, for xlsx"),
        (cell(match={}), "a cell needs a match"),
        (cell(url="http://data.cdc.gov/x"), "https address"),
        (cell(url="https://example.org/x"), "not one the source's catalog entry names"),
        (cell(url=CENSUS), "not one the source's catalog entry names"),
        (cell(source_id="nope"), "not a catalogued open-licence source"),
        (cell(source_id="who_gho_hiv_incidence"), "not a catalogued open-licence source"),
        ({"rate": {"count": cell()}}, "count, population and per"),
        (rate(per=0), "above 0"),
        ({"ratio": [cell()]}, "two parts"),
    ],
)
def test_a_wrong_check_is_refused(catalogued: Registry, bad: Any, why: str) -> None:
    with pytest.raises(gp.BadCheck, match=why):
        check(bad, catalogued)


# ------------------------------------------------------------------------------------------------ parsing


def zipped(parts: Mapping[str, str | bytes]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        for name, data in parts.items():
            zf.writestr(name, data)
    return out.getvalue()


MAIN = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'


def workbook() -> bytes:
    """Two sheets; the second has a shared, an inline and two numeric cells, and skips line 2."""
    office = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    sheets = "".join(f'<sheet name="{n}" r:id="r{i}"/>' for i, n in enumerate(("Notes", "Data"), 1))
    rels = '<Relationship Id="r1" Target="worksheets/s1.xml"/><Relationship Id="r2" Target="/xl/worksheets/s2.xml"/>'
    data = (
        '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="inlineStr"><is><t>Cases</t></is></c></row>'
        '<row r="3"><c r="A3"><v>2022.0</v></c><c r="B3"><v>12.300000000000001</v></c>'
        '<c r="AB3" t="str"><v>x</v></c><c r="C3"/></row>'
    )
    return zipped(
        {
            "xl/workbook.xml": f'<workbook {MAIN} xmlns:r="{office}"><sheets>{sheets}</sheets></workbook>',
            "xl/_rels/workbook.xml.rels": f"<Relationships>{rels}</Relationships>",
            "xl/sharedStrings.xml": f"<sst {MAIN}><si><t>{escape('Year')}</t></si></sst>",
            "xl/worksheets/s1.xml": f"<worksheet {MAIN}><sheetData/></worksheet>",
            "xl/worksheets/s2.xml": f"<worksheet {MAIN}><sheetData>{data}</sheetData></worksheet>",
        }
    )


def read(body: bytes, **spec: Any) -> Decimal:
    made = cell(**spec)
    return gp.pick(gp.rows_of(body, made), made)


ROWS = [{"state": "WI", "total": "5,012"}, {"state": "MN", "total": 3}]


@pytest.mark.parametrize(
    ("body", "spec", "figure"),
    [
        (json.dumps(ROWS).encode(), {}, "5012"),
        (json.dumps({"data": ROWS}).encode(), {"sheet": "data"}, "5012"),
        (json.dumps(ROWS).encode(), {"match": {"total": 3}}, "3"),
        (b"\xef\xbb\xbfstate,total\nWI,7\n", {"format": "csv"}, "7"),
        (b"state,total\nWI,8\nCura\xe7ao,1\n", {"format": "csv"}, "8"),
        # header_row counts records: the first record holds a line break.
        (b'"a\nb",x\nstate,total\nWI,9\n', {"format": "csv", "header_row": 2}, "9"),
        (zipped({"a/b c.csv": "state,total\nWI,4\n"}), {"format": "csv", "member": "a/b c.csv"}, "4"),
        (
            workbook(),
            {"format": "xlsx", "sheet": "Data", "match": {"Year": "2022"}, "column": "Cases"},
            "12.3",
        ),
        (
            workbook(),
            {"format": "xlsx", "sheet": "Data", "header_row": 0, "match": {"AB": "x"}, "column": "A"},
            "2022",
        ),
    ],
)
def test_each_format_is_read(body: bytes, spec: dict[str, Any], figure: str) -> None:
    assert read(body, **spec) == Decimal(figure)


@pytest.mark.parametrize(
    ("body", "spec", "why"),
    [
        (b"{}", {}, "not a list of rows"),
        (b"[]", {"sheet": "data"}, "not a list of rows"),
        (b"[]", {}, "0 rows of the publisher's file match"),
        (json.dumps([ROWS[0], ROWS[0]]).encode(), {}, "2 rows"),
        (b'[{"state": "WI", "total": "N"}]', {}, "holds no number \\('N'\\)"),
        (b'[{"state": "WI"}]', {}, "no such column or a blank"),
        (b"state,total\n", {"format": "csv", "header_row": 3}, "no header line 3"),
        (zipped({"a.csv": ""}), {"format": "csv", "member": "b.csv"}, "zip has no file b.csv"),
        (workbook(), {"format": "xlsx", "sheet": "Gone"}, "no sheet Gone"),
    ],
)
def test_what_cannot_be_read_says_why(body: bytes, spec: dict[str, Any], why: str) -> None:
    with pytest.raises(gp.Unreadable, match=why):
        read(body, **spec)


def test_a_file_in_a_zip_is_never_read_past_the_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gp, "MAX_PART_BYTES", 10)
    with pytest.raises(gp.Unreadable, match="too big"):
        read(zipped({"a.csv": "x" * 11}), format="csv", member="a.csv")


# ------------------------------------------------------------------------------------------------ reading


class Web:
    """A stand-in for the fetcher and the clock."""

    def __init__(self, files: Mapping[str, bytes]) -> None:
        self.files, self.now = files, 100.0
        self.got: list[tuple[str, frozenset[str]]] = []
        self.slept: list[float] = []

    def get(self, url: str, hosts: frozenset[str], max_seconds: float) -> bytes:
        self.got.append((url, hosts))
        if url not in self.files:
            raise FetchRefused("http_error", "The publisher answered with status 403.")
        return self.files[url]

    def reader(self, catalogued: Registry) -> gp.Publisher:
        return gp.Publisher(catalogued, self.get, sleep=self.slept.append, clock=lambda: self.now)


def test_a_rate_is_fetched_from_the_named_sources_hosts_once_and_paced(catalogued: Registry) -> None:
    web = Web({URL: json.dumps(ROWS).encode(), CENSUS: b"state,POP\nWI,1000000\n", URL + "?b": b"[]"})
    reader = web.reader(catalogued)
    own = catalogued.get("cdc_lyme_county")
    assert reader.read(rate(), own) == Decimal("501.2")
    assert reader.read({"ratio": [cell(), cell()]}, own) == 1
    assert [u for u, _ in web.got] == [URL, CENSUS] and web.slept == []
    assert web.got[1][1] == frozenset({"www2.census.gov", "www.census.gov"})  # Census's hosts alone
    with pytest.raises(gp.Unreadable, match="0 rows"):
        reader.read(cell(url=URL + "?b"), own)
    assert web.slept == [gp.MIN_INTERVAL_S]


@pytest.mark.parametrize(
    ("files", "why"),
    [
        ({}, "was not fetched: The publisher answered with status 403"),
        ({URL: b"<html>"}, "could not be parsed \\(JSONDecodeError\\)"),
    ],
)
def test_a_refusal_or_a_damaged_file_is_unreadable(
    catalogued: Registry, files: dict[str, bytes], why: str
) -> None:
    with pytest.raises(gp.Unreadable, match=why):
        Web(files).reader(catalogued).read(cell(), catalogued.get("cdc_lyme_county"))


def test_a_failed_address_and_a_host_that_timed_out_are_not_asked_again(catalogued: Registry) -> None:
    own = catalogued.get("cdc_lyme_county")
    web = Web({})
    reader = web.reader(catalogued)
    for _ in range(2):
        with pytest.raises(gp.Unreadable, match="status 403"):
            reader.read(cell(), own)
    with pytest.raises(gp.Unreadable, match="status 403"):
        reader.read(cell(url=URL + "?b"), own)  # another address on the host is still tried
    assert [u for u, _ in web.got] == [URL, URL + "?b"]

    asked: list[str] = []

    def hangs(url: str, hosts: frozenset[str], max_seconds: float) -> bytes:
        asked.append(url)
        raise FetchRefused("timeout", "The publisher took too long to answer.")

    slow = gp.Publisher(catalogued, hangs, sleep=web.slept.append)
    for url in (URL, URL + "?b"):
        with pytest.raises(gp.Unreadable, match="took too long"):
            slow.read(cell(url=url), own)
    assert asked == [URL]


def test_reading_publishers_stops_when_the_runs_time_is_spent(catalogued: Registry) -> None:
    web = Web({URL: json.dumps(ROWS).encode()})
    reader = web.reader(catalogued)
    own = catalogued.get("cdc_lyme_county")
    first = reader.read(cell(), own)
    web.now += gp.BUDGET_S
    with pytest.raises(gp.Unreadable, match="time for reading publishers was spent"):
        reader.read(cell(url=URL + "?b"), own)
    assert reader.read(cell(), own) == first and [u for u, _ in web.got] == [URL]


def test_dividing_by_nothing_is_unreadable(catalogued: Registry) -> None:
    web = Web({URL: json.dumps(ROWS).encode(), CENSUS: b"state,POP\nWI,0\n"})
    with pytest.raises(gp.Unreadable, match="divide by is 0"):
        web.reader(catalogued).read(rate(), catalogued.get("cdc_lyme_county"))
